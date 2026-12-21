"""Hook endpoints for hosted mode (decision 0018). Bearer API key required.

Only derived observations are accepted, in strictly checked shapes: a client cannot send code
content here even if it tried (decision 0016).
"""

import math
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import UTC, datetime
from http import HTTPStatus
from typing import Any
from uuid import UUID

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from commons.domain.commands import MAX_KEY_LENGTH, MAX_SCOPE_DEPTH, MAX_SCOPES, cut_words
from commons.domain.entries import Proposal
from commons.domain.errors import (
    InvalidInputError,
    NotFoundError,
    NotPermittedError,
    RateLimitedError,
)
from commons.domain.injection import Cue, injection_config, push_path, stricter
from commons.domain.keys import KeyHolder
from commons.domain.matcher import MAX_DESCRIPTION_WORDS
from commons.domain.observations import (
    MAX_COMMAND_LENGTH,
    MAX_TOKENS,
    DocLookup,
    TaskCost,
    command_tail,
    split_library_id,
)
from commons.domain.outcomes import Usage
from commons.domain.prompts import PromptVersion
from commons.domain.recoveries import CaptureConfig, capture_config
from commons.domain.survival import SurvivalVerdict
from commons.domain.usage import UseObservation
from commons.privacy.error_signatures import (
    MAX_LIBRARY_LENGTH,
    MAX_TEMPLATE_LENGTH,
    MAX_TYPE_LENGTH,
    ErrorSignature,
    signature,
)
from commons.privacy.redaction import scrub
from commons.privacy.test_ids import TEST_ID_KEYS
from commons.service import (
    agent_text,
    capture,
    contributors,
    deletions,
    events,
    fallback,
    hooks,
    imports,
)
from commons.service import injection as injection_service
from commons.service.identity import acting_as, current_reporter
from commons.service.keys import check_key
from commons.store.connection import Connection
from commons.store.environments import public_package_names
from commons.store.recoveries import finish_capture, recovery_reporter
from commons.store.searches import privacy_mode

ConnectionFactory = Callable[[], AbstractContextManager[Connection]]
Body = dict[str, Any]
Handler = Callable[[Connection, Body], Body]

_SHA256 = re.compile(r"[0-9a-f]{64}")
_MATCH_HASH = re.compile(r"[0-9a-f]{16}")  # a command run's setup, program, scopes
# A run's test ids: a 4,000-character output tail names far fewer; redaction can lengthen one.
MAX_TEST_IDS = 1000
MAX_TEST_ID_LENGTH = 1000
# An inject cue: a 4,000-character output tail plus its command; Postgres parses it per push.
MAX_QUERY_LENGTH = 8000
_SHORT_HASH = re.compile(r"[0-9a-f]{12}")
_REFUSALS = {400: "invalid_input", 401: "unauthorized", 403: "forbidden", 429: "rate_limited"}
_USAGES: frozenset[Usage | None] = frozenset({"yes", "partial", "no", None})
_COST_FIELDS = {"tokens_in", "tokens_out", "wall_clock_seconds"}
_FORK_COST = frozenset({*capture.USAGE_KEYS, "duration_ms", "num_turns"})


def hook_routes(connection: ConnectionFactory) -> list[Route]:
    """Return the hosted hook API: one POST route per hook step."""
    handlers: dict[str, Handler] = {
        "ping": lambda _conn, _body: {},  # answered with the key's scope
        "session-start": _session_start,
        "tool-use": _tool_use,
        "retrievals": _retrievals,
        "stop": _stop,
        "survival": _survival,
        "artifact-frequencies": _artifact_frequencies,
        "public-packages": lambda conn, _body: {"names": public_package_names(conn)},
        "similar": _similar,
        "inject": _inject,
        "prompt": _prompt,
        "drop-to-entry": _drop_to_entry,
        "mine": _mine,
        "delete-mine": _delete_mine,
        "feedback": lambda conn, _body: {"line": contributors.session_feedback(conn)},
        "import": _import,
        "capture-claim": _capture_claim,
        "capture-begin": _capture_begin,
        "capture-finish": _capture_finish,
    }
    return [
        Route(
            f"/api/hooks/{name}",
            _endpoint(connection, handler, name),
            methods=["POST"],
        )
        for name, handler in handlers.items()
    ]


def _endpoint(
    connection: ConnectionFactory, handler: Handler, name: str
) -> Callable[[Request], Awaitable[Response]]:
    async def endpoint(request: Request) -> Response:
        started = time.perf_counter()
        key = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        body = await request.json() if await request.body() else {}
        if isinstance(body, dict):
            result = await run_in_threadpool(_run, connection, handler, key, body)
        else:
            result = _error(400, "invalid_input", "Body must be a JSON object.")
        payload = None if isinstance(result, Response) else result[0]
        status = result.status_code if isinstance(result, Response) else HTTPStatus.OK
        # One line per hook call (decision 0037): who, which, how it went, which task.
        events.event(
            "hook_call",
            hook=name,
            ok=status == HTTPStatus.OK,
            status=int(status),
            error=_REFUSALS.get(status, None if status == HTTPStatus.OK else "error"),
            key=events.short_key(key),
            task_id=None if payload is None else payload.get("task_id"),
            ms=round((time.perf_counter() - started) * 1000),
        )
        if payload is None:
            return result if isinstance(result, Response) else JSONResponse({})
        if name == "ping" and isinstance(result, tuple):  # answered with the key's scope
            return JSONResponse({**payload, "scope": result[1]})
        return JSONResponse(payload)

    return endpoint


def _run(
    connection: ConnectionFactory, handler: Handler, key: str, body: Body
) -> Response | tuple[Body, str]:
    """Return the handler's result and the key's scope, or an error response."""
    with connection() as conn:
        holder = _authorize(conn, key)
        if isinstance(holder, Response):
            return holder
        try:
            _check_privacy(holder)
            with acting_as(holder.reporter_id, test=holder.test, key_id=holder.key_id):
                return handler(conn, body), holder.scope
        except (PermissionError, InvalidInputError, KeyError, TypeError, ValueError) as error:
            return _refusal(error)


def _refusal(error: Exception) -> Response:
    """Return the response for an error a handler raised: 429, 403, or 400 for bad input."""
    if isinstance(error, RateLimitedError):
        limited = _error(429, "rate_limited", str(error))
        limited.headers["retry-after"] = str(error.retry_after)
        return limited
    if isinstance(error, NotPermittedError):
        return _error(403, "forbidden", str(error))
    if isinstance(error, PermissionError):
        raise error
    return _error(400, "invalid_input", str(error))


def _authorize(conn: Connection, key: str) -> KeyHolder | Response:
    """Return the key's holder, or the 401/403 response to send instead."""
    check = check_key(conn, key) if key else None
    if check is None or check.holder is None:
        detail = check.message() if check else "send `Authorization: Bearer <key>`"
        return _error(401, "unauthorized", f"Hook API: {detail}.")
    if not check.holder.allows("agent"):
        return _error(403, "forbidden", "Hooks need an agent key, not a review key.")
    return check.holder


def _check_privacy(holder: KeyHolder) -> None:
    if holder.privacy_default == "local":
        msg = "Your privacy mode is `local`; nothing is sent to a hosted server (decision 0014)."
        raise NotPermittedError(msg)


def _error(status: int, code: str, message: str) -> Response:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def _session_id(body: Body) -> str:
    session_id = body["session_id"]
    if not isinstance(session_id, str) or not session_id:
        msg = "session_id must be a non-empty string."
        raise InvalidInputError(msg)
    return session_id


def _model(body: Body) -> str | None:
    model = body.get("model")
    if model is not None and not isinstance(model, str):
        msg = "model must be a string."
        raise InvalidInputError(msg)
    return model


def _hook_prompt(body: Body) -> PromptVersion | None:
    """Return the client's hook version, named by the server from its hash alone (MIT-609).

    Hooks older than MIT-609 send no hash. Any label or text a client sends is ignored.
    """
    short_hash = body.get("prompt_hash")
    if short_hash is None:
        return None
    if not isinstance(short_hash, str) or not _SHORT_HASH.fullmatch(short_hash):
        msg = "prompt_hash must be 12 lowercase hex characters."
        raise InvalidInputError(msg)
    return agent_text.reported_hook_version(short_hash)


def _session_start(conn: Connection, body: Body) -> Body:
    task_id = hooks.session_start(conn, _session_id(body), _model(body), prompt=_hook_prompt(body))
    # The client sends a doc lookup's query only in full_trace; this tells it the mode.
    mode = privacy_mode(conn, current_reporter(conn), task_id)
    return {"task_id": str(task_id), "privacy_mode": mode}


def _tool_use(conn: Connection, body: Body) -> Body:
    file_change = _file_change(body.get("file_change"), body.get("file_change_tool"))
    env_change = _env_change(body.get("env_change"))  # absent from hooks before MIT-1033
    command_run = _command_run(body.get("command_run"))  # absent from hooks before MIT-942
    if command_run is not None:
        command_run |= _beside_command_run(body)
    if (agent := body.get("agent_id")) is not None:  # a subagent's call (MIT-945)
        if not (isinstance(agent, str) and _AGENT_ID.fullmatch(agent)):
            msg = "agent_id must be up to 100 letters, digits, - and _."
            raise InvalidInputError(msg)
        for record in (file_change, command_run, env_change):
            if record is not None:
                record["agent_id"] = agent
    if env_change is not None:
        hooks.record_env_change(conn, _session_id(body), env_change)
    hooks.record_tool_use(
        conn,
        _session_id(body),
        _test_run(body),
        file_change,
        _doc_lookup(body.get("doc_lookup")),
        command_run,
    )
    return {}


def _beside_command_run(body: Body) -> dict[str, object]:
    """Return the command run's fields older servers would refuse inside it, checked."""
    fields: dict[str, object] = {}
    if (words := body.get("description_words")) is not None:  # MIT-946
        if not _are_word_hashes(words):
            msg = f"description_words must be up to {MAX_DESCRIPTION_WORDS} 12-hex-digit hashes."
            raise InvalidInputError(msg)
        fields["description_words"] = words
    for name in ("setup", "target"):  # MIT-1033
        if (value := body.get(f"command_{name}")) is not None:
            if not (isinstance(value, str) and _MATCH_HASH.fullmatch(value)):
                msg = f"command_{name} must be a 16-hex-digit hash."
                raise InvalidInputError(msg)
            fields[name] = value
    if (scopes := body.get("command_scopes")) is not None:  # MIT-1033
        if not _are_scopes(scopes):
            msg = (
                f"command_scopes must be up to {MAX_SCOPES} lists of 1 to {MAX_SCOPE_DEPTH} "
                "16-hex-digit hashes."
            )
            raise InvalidInputError(msg)
        fields["scopes"] = scopes
    return fields


def _are_scopes(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= MAX_SCOPES
        and all(
            isinstance(scope, list)
            and 1 <= len(scope) <= MAX_SCOPE_DEPTH
            and all(isinstance(part, str) and _MATCH_HASH.fullmatch(part) for part in scope)
            for scope in value
        )
    )


def _env_change(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if not (
        isinstance(value, dict)
        and set(value) == {"change_sha256"}
        and _is_sha256(value["change_sha256"])
    ):
        msg = "env_change must be {change_sha256: SHA-256 hex digest}."
        raise InvalidInputError(msg)
    return dict(value)


_AGENT_ID = re.compile(r"[\w-]{1,100}", re.ASCII)


def _test_run(body: Body) -> dict[str, object] | None:
    """Return the run to store, with what the client sent beside it.

    That is the client's time of the run (absent before MIT-680), its test ids (absent before
    MIT-944) and a failed run's error signature (absent before MIT-943).
    """
    run = _run_shape(body.get("test_run"))
    if run is None:
        return None
    if (at := body.get("test_run_at")) is not None:
        run["at"] = _aware_time(at, "test_run_at").isoformat()
    if (tests := body.get("test_results")) is not None:
        run.update(_test_results(tests))
    if (found := body.get("test_run_error_signature")) is not None:
        run["error_signature"] = _error_signature(found).as_json()
    return run


_SIGNATURE_KEYS = frozenset({"error_type", "message_template", "library", "hash", "version"})
_SIGNATURE_HASH = re.compile(r"[0-9a-f]{16}")


def _error_signature(value: object) -> ErrorSignature:
    """Check a client's signature; keep its fields scrubbed, with the hash they give here."""
    if not (
        isinstance(value, dict)
        and set(value) == _SIGNATURE_KEYS
        and _short_text(value["error_type"], MAX_TYPE_LENGTH)
        # A bare raise or assert has an empty template, so this field alone may be empty.
        and isinstance(value["message_template"], str)
        and len(value["message_template"]) <= MAX_TEMPLATE_LENGTH
        and (value["library"] is None or _short_text(value["library"], MAX_LIBRARY_LENGTH))
        and isinstance(value["hash"], str)
        and _SIGNATURE_HASH.fullmatch(value["hash"])
        and type(value["version"]) is int
        and value["version"] > 0
    ):
        msg = (
            "test_run_error_signature must be {error_type, message_template, library, hash, "
            "version}: short strings (library may be null, message_template may be empty), "
            "16 hex digits, a positive integer."
        )
        raise InvalidInputError(msg)
    library = value["library"]
    found = signature(
        scrub(value["error_type"]),
        scrub(value["message_template"]),
        None if library is None else scrub(library),
        value["version"],
    )
    if not (found.message_template or found.library):  # withheld outside full_trace (MIT-994)
        return replace(found, hash=value["hash"])
    return found


def _short_text(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit


def _test_results(value: object) -> dict[str, object]:
    """Check a run's test ids: two short lists of strings and whether the output was cut."""
    if not (
        isinstance(value, dict)
        and set(value) == {*TEST_ID_KEYS, "tests_truncated"}
        and isinstance(value["tests_truncated"], bool)
        and all(_is_test_ids(value[key]) for key in TEST_ID_KEYS)
    ):
        msg = (
            "test_results must be {failed_tests: [str], passed_tests: [str], "
            f"tests_truncated: bool}}, at most {MAX_TEST_IDS} ids of at most "
            f"{MAX_TEST_ID_LENGTH} characters each."
        )
        raise InvalidInputError(msg)
    return dict(value)


def _is_test_ids(ids: object) -> bool:
    return (
        isinstance(ids, list)
        and len(ids) <= MAX_TEST_IDS
        and all(isinstance(t, str) and 0 < len(t) <= MAX_TEST_ID_LENGTH for t in ids)
    )


def _aware_time(value: object, name: str) -> datetime:
    """Return the time in UTC, which any offset Python accepts converts to and Postgres reads.

    Postgres can't cast an offset with fractional seconds, and a stored one would break every
    later Stop for the task.
    """
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
        utc = None if parsed is None or parsed.tzinfo is None else parsed.astimezone(UTC)
    except (ValueError, OverflowError):  # OverflowError: a year edge shifted out of range
        utc = None
    if utc is None:
        msg = f"{name} must be an ISO time with a UTC offset."
        raise InvalidInputError(msg)
    return utc


def _run_shape(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if not (
        isinstance(value, dict)
        and set(value) == {"command", "exit_code"}
        and isinstance(value["command"], str)
        and isinstance(value["exit_code"], int)
    ):
        msg = "test_run must be {command: str, exit_code: int}."
        raise InvalidInputError(msg)
    # Older hooks send long commands whole; keep the end, where the test runner is.
    return {"command": scrub(command_tail(value["command"])), "exit_code": value["exit_code"]}


def _file_change(value: object, tool: object) -> dict[str, object] | None:
    """Return the file change; `tool` (beside it, for older servers) marks one Bash made."""
    if value is None:
        return None
    if tool not in {None, "Bash"}:
        msg = "file_change_tool must be Bash."
        raise InvalidInputError(msg)
    if not (
        isinstance(value, dict)
        and set(value) == {"path_sha256", "content_sha256"}
        and all(isinstance(v, str) and _SHA256.fullmatch(v) for v in value.values())
    ):
        msg = "file_change must be {path_sha256, content_sha256}, both SHA-256 hex digests."
        raise InvalidInputError(msg)
    return dict(value) | ({"tool": tool} if tool else {})


def _doc_lookup(value: object) -> DocLookup | None:
    if value is None:
        return None
    if not (
        isinstance(value, dict)
        and set(value) == {"library_id", "version", "query"}
        and _is_library(value["library_id"], value["version"])
        and (value["query"] is None or isinstance(value["query"], str))
    ):
        msg = "doc_lookup must be {library_id: /org/project, version: str, query: str or null}."
        raise InvalidInputError(msg)
    return DocLookup(value["library_id"], value["version"], value["query"])


_COMMAND_RUN = frozenset({"key", "key_version", "exit_code", "is_test", "at"})
_COMMAND_RUN_OPTIONAL = frozenset({"description_sha256", "description"})
_WORD_HASH = re.compile(r"[0-9a-f]{12}")


def _command_run(value: object) -> dict[str, object] | None:
    """Return the command run to store: key and description scrubbed then cut, time in UTC.

    `record_tool_use` then keeps the key and description as the task's privacy mode allows
    (MIT-983).
    """
    if value is None:
        return None
    if not (
        isinstance(value, dict)
        and _COMMAND_RUN <= set(value) <= _COMMAND_RUN | _COMMAND_RUN_OPTIONAL
        and isinstance(value["key"], str)
        and _is_int(value["key_version"])
        and (value["exit_code"] is None or _is_int(value["exit_code"]))
        and isinstance(value["is_test"], bool)
        and _is_sha256(value.get("description_sha256", "0" * 64))
        and isinstance(value.get("description", ""), str)
    ):
        msg = (
            "command_run must be {key: str, key_version: int, exit_code: int or null, "
            "is_test: bool, at: time, description_sha256?: SHA-256 hex, description?: str}."
        )
        raise InvalidInputError(msg)
    run = {**value, "key": cut_words(scrub(value["key"]), MAX_KEY_LENGTH)}
    run["at"] = _aware_time(value["at"], "command_run.at").isoformat()
    if "description" in run:
        run["description"] = cut_words(scrub(value["description"]), MAX_COMMAND_LENGTH)
    return run


def _are_word_hashes(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= MAX_DESCRIPTION_WORDS
        and all(isinstance(word, str) and _WORD_HASH.fullmatch(word) for word in value)
    )


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_library(library_id: object, version: object) -> bool:
    """Whether library_id and version are what the client splits a Context7 id into."""
    if not isinstance(library_id, str) or not isinstance(version, str):
        return False
    full = f"{library_id}/{version}" if version else library_id
    return split_library_id(full) == (library_id, version)


def _retrievals(conn: Connection, body: Body) -> Body:
    items = hooks.retrievals_to_judge(conn, _session_id(body))
    return {
        "retrievals": [
            {
                "retrieval_id": str(item.retrieval_id),
                "entry_id": str(item.entry_id),
                "fix": item.fix,
                "retrieved_at": item.retrieved_at.isoformat(),
                "reported": item.reported,
                "quoted_change": item.quoted_change,
                "anchors": item.anchors,
                "shown_at": item.shown_at.isoformat() if item.shown_at else None,
            }
            for item in items
        ]
    }


def _inject(conn: Connection, body: Body) -> Body:
    """Render a push path's injection on the server, which owns the templates (MIT-950).

    `check` (since MIT-953) is the command key of the failing check that cued it, cut and
    redacted as a command run's key is, so the two match.
    """
    query, environment, check = body["query"], body.get("environment"), body.get("check")
    if not (
        isinstance(query, str)
        and len(query) <= MAX_QUERY_LENGTH
        and (environment is None or isinstance(environment, dict))
        and (check is None or isinstance(check, str))
    ):
        msg = (
            f"query must be a string of at most {MAX_QUERY_LENGTH} characters, "
            "environment an object and check a string."
        )
        raise InvalidInputError(msg)
    hashed = body.get("signature")  # the failure paths' error signature hash (MIT-951)
    if hashed is not None and not (isinstance(hashed, str) and _SIGNATURE_HASH.fullmatch(hashed)):
        msg = "signature must be an error signature hash, 16 hex digits."
        raise InvalidInputError(msg)
    check = None if check is None else cut_words(scrub(check), MAX_KEY_LENGTH)
    cue = Cue(push_path(body["path"]), query, environment, signature=hashed, check=check)
    # The store's own config (the operator's, MIT-1039) is the ceiling: the client's settings,
    # read over it, may only tighten it. A client's 0 (an eval session) is parsed, then raised
    # to the store's rate by stricter.
    limits = injection_service.store_injection(conn)
    client = injection_config(body.get("injection"), holdout_off=True, default=limits)
    config = stricter(client, limits)
    injection = injection_service.inject_for_session(conn, _session_id(body), cue, config)
    if injection is None:  # nothing in Commons: the fallback may ask outside (MIT-966)
        injection = fallback.fallback_for_session(conn, _session_id(body), cue, config)
    if injection is None:
        return {"context": None, "entry_ids": []}
    return {"context": injection.text, "entry_ids": [str(e) for e in injection.entry_ids]}


def _prompt(conn: Connection, body: Body) -> Body:
    """Record a submitted prompt as a task-segment boundary: its hash and time, never its text."""
    if not _is_sha256(body.get("prompt_sha256")):
        msg = "prompt_sha256 must be a SHA-256 hex digest."
        raise InvalidInputError(msg)
    at = _aware_time(body.get("at"), "at").isoformat()
    hooks.record_prompt(conn, _session_id(body), {"prompt_sha256": body["prompt_sha256"], "at": at})
    return {}


def _drop_to_entry(conn: Connection, body: Body) -> Body:
    """Record a full_trace session as entry mode: the client saw it touch others' code."""
    hooks.session_drops_to_entry(conn, _session_id(body))
    return {}


def _mine(conn: Connection, _body: Body) -> Body:
    return {"entries": [_mine_json(entry) for entry in contributors.my_entries(conn)]}


def _delete_mine(conn: Connection, body: Body) -> Body:
    """Erase one of the key holder's entries (`entry_id`), or all of them (`all: true`)."""
    if body.get("all") is True:
        entry_id = None
    elif isinstance(body.get("entry_id"), str):
        entry_id = UUID(body["entry_id"])
    else:
        msg = "Send entry_id, or all: true."
        raise InvalidInputError(msg)
    try:
        return {"deleted": deletions.delete_mine(conn, entry_id)}
    except NotFoundError as error:
        raise InvalidInputError(str(error)) from error


def _mine_json(entry: dict[str, Any]) -> Body:
    return {
        **{k: entry[k] for k in ("symptom", "status", "last_decision", "last_reason")},
        "entry_id": str(entry["id"]),
        "created_at": entry["created_at"].isoformat(),
        "retrievals_30d": entry["retrievals_30d"],
        "used": entry["used"],
        "worked": entry["worked"],
        "risks": len(entry["risk_report"].get("findings", [])),
        "redactions": len(entry["redaction_report"].get("findings", [])),
    }


def _similar(conn: Connection, body: Body) -> Body:
    text = body["text"]
    if not isinstance(text, str) or not text.strip():
        msg = "text must be a non-empty string."
        raise InvalidInputError(msg)
    return {"similar": [{"entry_id": str(e), "score": s} for e, s in imports.similar(conn, text)]}


def _import(conn: Connection, body: Body) -> Body:
    entry, origin = body["entry"], body["imported_from"]
    if not isinstance(entry, dict) or not isinstance(origin, dict):
        msg = "entry and imported_from must be objects."
        raise InvalidInputError(msg)
    proposal = Proposal(
        symptom=str(entry["symptom"]),
        environment=dict(entry["environment"]),
        cause=str(entry["cause"]),
        fix=str(entry["fix"]),
        domains=tuple(str(d) for d in entry["domains"]),
        repro=None if entry.get("repro") is None else str(entry["repro"]),
        task_id=uuid.uuid4(),
    )
    kept = {k: str(origin[k]) for k in ("local_entry_id", "model", "created_at") if k in origin}
    result = imports.import_entry(conn, proposal, kept, str(origin.get("model") or "unknown"))
    return {"entry_id": str(result.entry_id), "status": result.status}


def _artifact_frequencies(conn: Connection, _body: Body) -> Body:
    frequencies = hooks.artifact_frequencies(conn)
    return {"entries": frequencies.entries, "counts": dict(frequencies.counts)}


def _quote_matches(value: object) -> dict[str, float]:
    """Parse `quote_match`: retrieval ids to the share of a quoted change found (model E)."""
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(v, int | float) and not isinstance(v, bool) and 0 <= v <= 1
        for v in value.values()
    ):
        msg = "quote_match must map retrieval ids to shares between 0 and 1."
        raise InvalidInputError(msg)
    return {str(k): float(v) for k, v in value.items()}


def _times(value: object, name: str) -> dict[str, datetime | None]:
    """Parse a map of retrieval ids to ISO times or null."""
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        v is None or isinstance(v, str) for v in value.values()
    ):
        msg = f"{name} must map retrieval ids to ISO times with a time zone, or null."
        raise InvalidInputError(msg)
    msg = f"{name} must map retrieval ids to ISO times with a time zone, or null."
    try:
        times = {str(k): datetime.fromisoformat(v) if v else None for k, v in value.items()}
    except ValueError as error:
        raise InvalidInputError(msg) from error
    if any(t is not None and t.tzinfo is None for t in times.values()):
        raise InvalidInputError(msg)
    return times


def _stop(conn: Connection, body: Body) -> Body:
    used_in = body.get("used", {})
    if not isinstance(used_in, dict) or not all(v in _USAGES for v in used_in.values()):
        msg = "used must map retrieval ids to yes, partial, no, or null."
        raise InvalidInputError(msg)
    matched_in = body.get("matched_at")  # absent from hooks older than decision 0036
    if matched_in is not None and not isinstance(matched_in, dict):
        msg = "matched_at must map retrieval ids to ISO times or null."
        raise InvalidInputError(msg)
    matched = matched_in or {}
    quoted = _quote_matches(body.get("quote_match"))  # absent from hooks before MIT-962
    touched = _times(body.get("anchors_at"), "anchors_at")  # absent from hooks before MIT-959
    used = {
        UUID(k): UseObservation(
            v,
            datetime.fromisoformat(matched[k]) if matched.get(k) else None,
            quoted.get(k),
            anchors_at=touched.get(k),
            anchors_checked=k in touched,
        )
        for k, v in used_in.items()
    }
    result = hooks.finish_turn(
        conn,
        _session_id(body),
        _model(body),
        used,
        hooks.TurnSeen(
            paired=matched_in is not None,
            cost=_cost(body.get("cost")),  # absent from hooks older than MIT-600
            fixed_failing_command=body.get("fixed_failing_command") is True,  # since MIT-652
            capture=_client_capture(body.get("capture")),
        ),
    )
    if result is None:
        return {"task_id": None, "unreported": []}
    # Clients before MIT-1022 block Stop on this list and ask for `report`, which only an
    # agent-driven server still serves on /mcp (MIT-1023), so the shipped server sends none.
    unreported = result.unreported if agent_text.variant().agent_driven else []
    return {
        "task_id": str(result.task_id),
        "unreported": [str(e) for e in unreported],
        "fixed_failing_tests": result.fixed_failing_tests,
        "fixed_test_ids": sorted(result.fixed_test_ids),
        "searched": result.searched,
        "nudge": result.nudge,
    }


def _client_capture(value: object) -> CaptureConfig:
    """Parse the client's capture settings; one that names no trigger never forks.

    Hooks before MIT-945 send none, and before MIT-1021 only detection settings.
    """
    if value is None:
        value = {}
    return capture_config({"trigger": "off", **value} if isinstance(value, dict) else value)


def _capture_claim(conn: Connection, body: Body) -> Body:
    """Mark the session's new recoveries `forked` for the client's fork (MIT-1021)."""
    claimed = capture.claim(conn, _session_id(body), capture_config(body.get("capture")))
    return {"recoveries": [str(recovery_id) for recovery_id in claimed]}


def _own_recovery(conn: Connection, body: Body) -> UUID | None:
    """Return the body's recovery id if it is the key holder's, else None."""
    recovery_id = UUID(str(body["recovery_id"]))
    return recovery_id if recovery_reporter(conn, recovery_id) == current_reporter(conn) else None


def _capture_begin(conn: Connection, body: Body) -> Body:
    """Record a fork's start; send its window, prompt version and tool names, or null.

    Null for another's recovery. Only data goes back: the client renders the prompt from its
    own text for that version, or refuses to fork (MIT-1037).
    """
    recovery_id = _own_recovery(conn, body)
    task = body.get("capture_task_id")  # every client sends one; older ones a throwaway
    capture_task = None if task is None else UUID(str(task))
    start = None if recovery_id is None else capture.begin(conn, recovery_id, capture_task)
    if start is None:
        return {"window": None}
    window = start.window
    return {
        "prompt_version": start.version,
        "tools": list(start.tools),
        "window": {
            "session_id": window.session_id,
            "check_kind": window.check_kind,
            "attempts": window.attempts,
            "first_failed_at": window.first_failed_at.isoformat(),
            "passed_at": window.passed_at.isoformat(),
            "command": window.command,
            "errors": list(window.errors),
            "model": window.model,
        },
    }


def _capture_finish(conn: Connection, body: Body) -> Body:
    """Record a fork's outcome from what it proposed under its task id, and its cost.

    Only for a recovery whose fork is running (`forked`): `finish_capture` refuses any other.
    """
    cost, failed = body["cost"], body["failed"]
    if not isinstance(failed, bool) or not _is_fork_cost(cost):
        msg = f"failed must be a boolean and cost map {', '.join(_FORK_COST)} to counts."
        raise InvalidInputError(msg)
    recovery_id = _own_recovery(conn, body)
    if recovery_id is None:
        msg = f"No recovery {body['recovery_id']}."
        raise InvalidInputError(msg)
    capture_task = UUID(str(body["capture_task_id"]))
    return {"status": finish_capture(conn, recovery_id, capture_task, cost, failed=failed)}


def _is_fork_cost(value: object) -> bool:
    if not isinstance(value, dict) or not set(value) <= _FORK_COST:
        return False
    return all(_is_int(v) and 0 <= v <= MAX_TOKENS for v in value.values())


def _survival(conn: Connection, body: Body) -> Body:
    """Store a survival verdict (model H): three values, never code or commit ids."""
    landed, reverted, days = body["landed"], body["reverted"], body["survived_days"]
    shaped = isinstance(landed, bool) and isinstance(reverted, bool)
    counted = days is None or (isinstance(days, int) and not isinstance(days, bool) and days >= 0)
    if not shaped or not counted or (reverted and not landed) or (landed != (days is not None)):
        msg = (
            "landed and reverted must be booleans (reverted only if landed), and survived_days "
            "a non-negative integer when landed, else null."
        )
        raise InvalidInputError(msg)
    verdict = SurvivalVerdict(landed=landed, reverted=reverted, survived_days=days)
    retrieval_id = UUID(str(body["retrieval_id"]))
    return {"recorded": hooks.record_survival(conn, _session_id(body), retrieval_id, verdict)}


def _cost(value: object) -> dict[UUID, TaskCost]:
    """Check the task's cost after each retrieval: two token counts and seconds, per id."""
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(_is_cost(v) for v in value.values()):
        msg = (
            "cost must map retrieval ids to {tokens_in, tokens_out, wall_clock_seconds}: "
            "non-negative integer token counts and non-negative seconds."
        )
        raise InvalidInputError(msg)
    return {
        UUID(k): TaskCost(v["tokens_in"], v["tokens_out"], float(v["wall_clock_seconds"]))
        for k, v in value.items()
    }


def _is_cost(value: object) -> bool:
    if not isinstance(value, dict) or set(value) != _COST_FIELDS:
        return False
    tokens = (value["tokens_in"], value["tokens_out"])
    seconds = value["wall_clock_seconds"]
    return all(
        isinstance(t, int) and not isinstance(t, bool) and 0 <= t <= MAX_TOKENS for t in tokens
    ) and (
        isinstance(seconds, int | float)
        and not isinstance(seconds, bool)
        and math.isfinite(seconds)
        and seconds >= 0
    )
