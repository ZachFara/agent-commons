"""The Agent Commons MCP server (DESIGN.md §4). Tools are thin: parse, call service, shape JSON.

A working agent gets `commons_search` and `commons_get` only (the note's section 14, MIT-1023):
hooks push entries and the capture fork writes them. The fork's server (`--capture`, or
`/capture/mcp` hosted) adds `propose` and `report`. Review and statistics are the owner's, on
the dashboard and the CLI; only agent-driven eval variants still serve the old tool set.
"""

import argparse
import json
import os
import uuid
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.prompts import Prompt
from fastmcp.server.dependencies import get_http_request
from fastmcp.tools import Tool
from fastmcp.utilities.json_schema import dereference_refs
from pydantic import BaseModel, Field

from commons.domain.entries import Proposal
from commons.domain.models import model_name
from commons.domain.outcomes import Applied, OutcomeKind, Report
from commons.domain.prompts import PromptVersion, prompt_file, prompt_version
from commons.domain.reviews import PendingEntry, ReviewRequest
from commons.domain.search import MAX_LIMIT, SearchRequest
from commons.domain.status import StoreStatus
from commons.mcp.auth import ApiKeyVerifier, calling_reporter, require_review_scope
from commons.mcp.call_log import CallLog, log_calls_to_stdout
from commons.mcp.errors import StructuredValidationErrors, structured_errors
from commons.mcp.fork_proxy import run_fork_proxy
from commons.service import agent_text, proposals, reports, reviews, telemetry
from commons.service import capture as capture_service
from commons.service import search as search_service
from commons.service import status as status_service
from commons.service.contributors import FEEDBACK_SETTING
from commons.service.identity import serving_hosted
from commons.store.connection import Connection, connect

ConnectionFactory = Callable[[], AbstractContextManager[Connection]]

_TEXT = prompt_file("server")  # every description below lives in prompts/server.toml
_ARGUMENT = _TEXT.table("argument")
UNTRUSTED_NOTE = _TEXT.text("untrusted_note")

LOCAL_STORE = "local"
SERVICE = "commons-mcp"

TaskIdArg = Annotated[uuid.UUID, Field(description=_ARGUMENT["task_id"])]
OptionalTaskIdArg = Annotated[
    uuid.UUID | None,
    Field(description=_ARGUMENT["optional_task_id"]),
]
EntryIdArg = Annotated[uuid.UUID, Field(description=_ARGUMENT["entry_id"])]
QueryArg = Annotated[str, Field(description=_ARGUMENT["query"])]
EnvironmentArg = Annotated[
    dict[str, Any] | None,
    Field(description=_ARGUMENT["environment"]),
]
LimitArg = Annotated[int, Field(description=_ARGUMENT["limit"].format(max_limit=MAX_LIMIT))]


_APPLIED = _TEXT.table("argument.applied")
_PROPOSE, _REPORT = _TEXT.table("argument.propose"), _TEXT.table("argument.report")
_REASON = {
    decision: _TEXT.text(f"argument.{decision}.reason") for decision in ("approve", "reject")
}
_TOOLS = _TEXT.table("tools")


class AppliedArg(BaseModel, json_schema_extra={"description": _APPLIED["description"]}):
    """The shape of `report`'s `applied` argument; its served text is in prompts/server.toml."""

    entry_id: uuid.UUID = Field(description=_APPLIED["entry_id"])
    quoted_change: str = Field(description=_APPLIED["quoted_change"])


ModelArg = Annotated[
    str | None,
    Field(description=_ARGUMENT["model"]),
]
ViaArg = Annotated[
    Literal["subagent"] | None,
    Field(description=_ARGUMENT["via"]),
]


def build_server(
    connection: ConnectionFactory = connect, *, hosted: bool = False, capture: bool = False
) -> FastMCP:
    """Build the server. `connection` opens a database connection per tool call.

    `capture` serves the capture fork's tools (`agent_text.tool_names`). Hosted servers require
    an API key on every request (decision 0018). `search` and `propose`
    record the prompt version hashed below from the same objects FastMCP serves (MIT-566),
    and every tool call's log line and span carry its short hash (MIT-608).
    """
    shown = agent_text.variant()
    empty_note = shown.invite_note or UNTRUSTED_NOTE

    def propose(  # keyword-only: tools are always called with named arguments
        *,
        symptom: Annotated[str, Field(description=_PROPOSE["symptom"])],
        environment: Annotated[dict[str, Any], Field(description=_PROPOSE["environment"])],
        cause: Annotated[str, Field(description=_PROPOSE["cause"])],
        fix: Annotated[str, Field(description=_PROPOSE["fix"])],
        domains: Annotated[list[str], Field(description=_PROPOSE["domains"])],
        task_id: TaskIdArg,
        repro: Annotated[str | None, Field(description=_PROPOSE["repro"])] = None,
        model: ModelArg = None,
        failed_approaches: Annotated[
            list[str] | None, Field(description=_PROPOSE["failed_approaches"])
        ] = None,
        docs_say: Annotated[str | None, Field(description=_PROPOSE["docs_say"])] = None,
    ) -> dict[str, Any]:
        if capture and not hosted:  # a local fork's: what this machine observed wins (MIT-1044)
            environment = capture_service.with_observed(
                environment, capture_service.fork_observed()
            )
        proposal = Proposal(
            symptom=symptom,
            environment=environment,
            cause=cause,
            fix=fix,
            domains=tuple(domains),
            repro=repro,
            task_id=task_id,
            failed_approaches=tuple(failed_approaches or ()),
            docs_say=docs_say,
        )
        with structured_errors(), calling_reporter(), connection() as conn:
            result = proposals.propose(conn, proposal, model, prompt=version)
        return {
            "entry_id": str(result.entry_id),
            "status": result.status,
            "redaction_report": result.redaction_report,
            "store": _store(),
        }

    def search(
        *,
        query: QueryArg,
        task_id: OptionalTaskIdArg = None,
        environment: EnvironmentArg = None,
        limit: LimitArg = 5,
        model: ModelArg = None,
        via: ViaArg = None,
    ) -> dict[str, Any]:
        with structured_errors(), calling_reporter(), connection() as conn:
            task = search_service.call_task(conn, task_id)
            request = SearchRequest(query=query, task_id=task, environment=environment, limit=limit)
            hits = search_service.search(conn, request, model, prompt=version, path=via or "search")
        return {
            "note": UNTRUSTED_NOTE if hits else empty_note,
            "data": [hit.as_json() for hit in hits],
            "store": _store(),
        }

    def capture_search(
        *,
        query: QueryArg,
        task_id: TaskIdArg,
        environment: EnvironmentArg = None,
        limit: LimitArg = 5,
        model: ModelArg = None,
        via: ViaArg = None,
    ) -> dict[str, Any]:
        # The fork's task never gets a tasks row, so a fallback would log into the live session.
        return search(
            query=query, task_id=task_id, environment=environment, limit=limit, model=model, via=via
        )

    def report(
        *,
        task_id: TaskIdArg,
        entry_id: EntryIdArg,
        agent_assessment: Annotated[str, Field(description=_REPORT["agent_assessment"])],
        outcome: Annotated[OutcomeKind | None, Field(description=_REPORT["outcome"])] = None,
        evidence: Annotated[dict[str, Any] | None, Field(description=_REPORT["evidence"])] = None,
        applied: Annotated[AppliedArg | None, Field(description=_REPORT["applied"])] = None,
        model: ModelArg = None,
    ) -> dict[str, Any]:
        request = Report(
            task_id=task_id,
            entry_id=entry_id,
            agent_assessment=agent_assessment,
            outcome=outcome,
            evidence=evidence,
            applied=None if applied is None else Applied(applied.entry_id, applied.quoted_change),
        )
        with structured_errors(), calling_reporter(), connection() as conn:
            result = reports.report(conn, request, model)
        return {
            "outcome_id": str(result.outcome_id),
            "outcome": result.record.outcome,
            "outcome_source": result.record.outcome_source(),
        }

    get = _commons_get(connection, lambda: version)
    names = agent_text.tool_names(shown, capture=capture)
    searcher = capture_search if capture else search
    others = (*_owner_tools(connection, lambda: version), get)
    tools = _tools(shown, names, propose, searcher, report, *others)
    # `/commons:record` asks for propose and report, so only agent-driven variants offer it.
    prompts = _prompts() if shown.agent_driven and not capture else []
    version = _prompt_version(
        shown, tools, prompts, empty_note, capture=capture
    )  # read by search and propose
    server = FastMCP(
        "commons",
        instructions=shown.instructions,
        middleware=[CallLog(version.hash), StructuredValidationErrors()],
        mask_error_details=True,
        auth=ApiKeyVerifier(connection) if hosted else None,
        tools=tools,
    )
    return _with_prompts(server, prompts)


def _commons_get(
    connection: ConnectionFactory, served: Callable[[], PromptVersion]
) -> Callable[..., dict[str, Any]]:
    """Build `commons_get`; `served` returns the server's prompt version, hashed after the tools."""

    def commons_get(
        *,
        entry_id: EntryIdArg,
        task_id: OptionalTaskIdArg = None,
        model: ModelArg = None,
        via: ViaArg = None,
    ) -> dict[str, Any]:
        path = via or "mcp_get"
        with structured_errors(), calling_reporter(), connection() as conn:
            task = search_service.call_task(conn, task_id, entry_id)
            hit = search_service.get(conn, entry_id, task, model, prompt=served(), path=path)
        entry = {**hit.as_json(), "used_outcomes": hit.used_outcomes, "successes": hit.successes}
        return {"note": UNTRUSTED_NOTE, "data": [entry], "store": _store()}

    return commons_get


def _owner_tools(
    connection: ConnectionFactory, served: Callable[[], PromptVersion]
) -> tuple[Callable[..., dict[str, Any]], ...]:
    """Build `approve`, `reject`, `pending` and `status`: served to agent-driven variants only.

    `served` returns the server's prompt version, hashed after the tools.
    """

    def approve(
        *,
        entry_id: EntryIdArg,
        reason: Annotated[str | None, Field(description=_REASON["approve"])] = None,
        model: ModelArg = None,
    ) -> dict[str, Any]:
        request = ReviewRequest(
            entry_id=entry_id, decision="approve", reason=reason, source="agent"
        )
        with structured_errors(), calling_reporter(), connection() as conn:
            require_review_scope()
            result = reviews.review(conn, request, prompt=served(), model=model)
        return _review_json(entry_id, result)

    def reject(
        *,
        entry_id: EntryIdArg,
        reason: Annotated[str, Field(description=_REASON["reject"])],
        model: ModelArg = None,
    ) -> dict[str, Any]:
        request = ReviewRequest(entry_id=entry_id, decision="reject", reason=reason, source="agent")
        with structured_errors(), calling_reporter(), connection() as conn:
            require_review_scope()
            result = reviews.review(conn, request, prompt=served(), model=model)
        return _review_json(entry_id, result)

    def pending() -> dict[str, Any]:
        with structured_errors(), calling_reporter(), connection() as conn:
            entries = reviews.pending(conn)
        return {"note": UNTRUSTED_NOTE, "data": [_pending_json(entry) for entry in entries]}

    def status() -> dict[str, Any]:
        with structured_errors(), calling_reporter(), connection() as conn:
            result = status_service.status(conn)
        return _status_json(result)

    return approve, reject, pending, status


def _tools(
    shown: agent_text.Variant,
    names: tuple[str, ...],
    propose: Callable[..., Any],
    search: Callable[..., Any],
    report: Callable[..., Any],
    *others: Callable[..., Any],
) -> list[Tool]:
    """Return the tools named in `names`, in serving order, as the variant names them."""
    tools = [
        _described(
            Tool.from_function(propose, name=shown.propose_name, description=shown.propose),
            "propose",
            shown,
        ),
        _described(
            Tool.from_function(search, name=shown.search_name, description=shown.search),
            "search",
            shown,
        ),
        Tool.from_function(report, description=shown.report),
        *(Tool.from_function(tool, description=_TOOLS[tool.__name__]) for tool in others),
    ]
    return [tool for tool in tools if tool.name in names]


def _with_prompts(server: FastMCP, prompts: list[Prompt]) -> FastMCP:
    for prompt in prompts:
        server.add_prompt(prompt)
    return server


def _switched_on(setting: str) -> bool:
    return os.environ.get(setting, "off").strip().lower() == "on"


def _prompts() -> list[Prompt]:
    """Offer `/commons:record` unless COMMONS_RECORD_PROMPT=off (decision 0034; on by default)."""
    if os.environ.get("COMMONS_RECORD_PROMPT", "on").strip().lower() == "off":
        return []
    description = _TEXT.text("record_description")
    return [Prompt.from_function(_record, name="record", description=description)]


def _record() -> str:
    """`/commons:record`: review the session against the propose and report rules (0034)."""
    return agent_text.RECORD_PROMPT


def _prompt_version(
    shown: agent_text.Variant,
    tools: list[Tool],
    prompts: list[Prompt],
    empty_note: str,
    *,
    capture: bool,
) -> PromptVersion:
    """Hash every text an agent can read from this server, taken from what FastMCP serves.

    Templates only (the turn nudge before its task id is filled in, a marker for the
    feedback line), so ids and counts never make a new version (decision MIT-566).
    """
    surfaces = {
        "instructions": shown.instructions,
        "note/untrusted": UNTRUSTED_NOTE,
        "note/empty": empty_note,
    }
    for tool in tools:
        surfaces[f"tool/{tool.name}/description"] = tool.description or ""
        # FastMCP serves schemas with `$ref`s inlined (dereference_schemas), so hash them so.
        served = dereference_refs(tool.parameters)
        surfaces[f"tool/{tool.name}/input_schema"] = json.dumps(served, sort_keys=True)
        surfaces[f"tool/{tool.name}/_meta"] = json.dumps(tool.get_meta(), sort_keys=True)
    for prompt in prompts:
        surfaces[f"prompt/{prompt.name}/description"] = prompt.description or ""
    record = bool(prompts)
    if record:
        surfaces["record_prompt"] = agent_text.RECORD_PROMPT
    turn_nudge = agent_text.turn_nudge_setting()
    if turn_nudge in agent_text.TURN_NUDGES:
        surfaces["turn_nudge"] = agent_text.TURN_NUDGES[turn_nudge][0]
    if _switched_on(FEEDBACK_SETTING):
        surfaces["session_feedback"] = "on"
    label = agent_text.variant_label(turn_nudge=turn_nudge, record=record)
    return prompt_version(label + ("+capture" if capture else ""), surfaces)


def _store() -> str:
    """Name the store this call used: the hosted server's URL, or "local" over stdio.

    An agent repeats it when it tells the user what it searched or proposed, so a session
    still on the local server after a switch to a hosted one shows where its writes went.
    """
    try:
        request = get_http_request()
    except RuntimeError:
        return LOCAL_STORE
    return str(request.base_url).rstrip("/")


def _described(tool: Tool, role: str, shown: agent_text.Variant) -> Tool:
    """Apply a variant's argument descriptions for the tool playing `role` (search, propose)."""
    overrides = {argument: text for owner, argument, text in shown.arguments if owner == role}
    if not overrides:
        return tool
    properties = {
        name: {**schema, "description": overrides.get(name, schema.get("description"))}
        for name, schema in tool.parameters["properties"].items()
    }
    return tool.model_copy(update={"parameters": {**tool.parameters, "properties": properties}})


DECAYING_LISTED = 20


def _status_json(result: StoreStatus) -> dict[str, Any]:
    return {
        "entries_by_status": result.entries_by_status,
        "awaiting_human_review": result.awaiting_human_review,
        "last_30_days": {
            "retrievals": result.retrievals_30d,
            "tasks": result.tasks_30d,
            "outcomes": result.outcomes_30d,
        },
        "top_entries": [
            {
                "entry_id": str(top.entry_id),
                "symptom": top.symptom,
                "success_rate": top.success_rate(),
                "used_outcomes": top.used_outcomes,
            }
            for top in result.top_entries
        ],
        "decaying": result.decay_counts(),
        # Stale first; the counts above cover the rest, `commons report` lists every one.
        # Model names are reporter text outside `data`: re-checked for rows stored before MIT-987.
        "decaying_entries": [
            {
                "entry_id": str(flag.entry_id),
                "kind": flag.kind,
                "model": flag.model and model_name(flag.model),
            }
            for flag in result.decaying[:DECAYING_LISTED]
        ],
    }


def _review_json(entry_id: uuid.UUID, result: reviews.ReviewResult) -> dict[str, Any]:
    return {
        "entry_id": str(entry_id),
        "status": result.status,
        "human_reviewed": result.human_reviewed,
    }


def _pending_json(entry: PendingEntry) -> dict[str, Any]:
    return {
        "entry_id": str(entry.entry_id),
        "created_at": entry.created_at.isoformat(),
        "status": entry.status,
        "symptom": entry.symptom,
        "environment": entry.environment,
        "cause": entry.cause,
        "fix": entry.fix,
        "repro": entry.repro,
        "docs_say": entry.docs_say,
        "domains": entry.domains,
        "proposed_by_model": entry.proposed_by_model,
        "agent_reviews": entry.agent_reviews,
        "redaction_report": entry.redaction_report,
        "observed_signature": entry.observed_signature,
    }


def main(argv: Sequence[str] | None = None) -> None:
    """Run over stdio (local mode), or over streamable HTTP with API keys (hosted mode)."""
    parser = argparse.ArgumentParser(prog="commons-mcp", description=main.__doc__)
    parser.add_argument("--http", action="store_true", help="Serve hosted mode over HTTP.")
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind address.")
    parser.add_argument("--port", type=int, default=8000, help="HTTP port.")
    parser.add_argument(
        "--fork-proxy", action="store_true", help="A capture fork's proxy to the joined server."
    )
    parser.add_argument(
        "--capture", action="store_true", help="Serve the capture fork's tools (propose, report)."
    )
    args = parser.parse_args(argv)
    telemetry.configure(SERVICE)
    if args.fork_proxy:
        run_fork_proxy()
        return
    if not args.http:
        build_server(capture=args.capture).run(show_banner=False)
        return
    host: str = args.host
    port: int = args.port
    log_calls_to_stdout()
    with serving_hosted():
        build_server(hosted=True).run(transport="http", host=host, port=port, show_banner=False)
