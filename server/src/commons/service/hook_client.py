"""The hook side that runs on the user's machine (decision 0016).

It keeps the spool, matches test runners, reads the transcript, and computes `used`, then
sends only derived data to a backend: the local database, or a hosted server.
"""

import hashlib
import json
import platform
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

import httpx2

from commons.domain.commands import (
    KEY_VERSION,
    MAX_KEY_LENGTH,
    MAX_SCOPES,
    SHORT_HASH,
    check_exit_code,
    command_key,
    command_setup,
    command_target,
    cut_words,
    target_scopes,
)
from commons.domain.errors import (
    InvalidInputError,
    NotInitializedError,
    NotPermittedError,
    RateLimitedError,
)
from commons.domain.event_rule import anchors_touched_at
from commons.domain.injection import Cue
from commons.domain.lockfiles import is_lockfile, named_libraries, parse_lockfile
from commons.domain.matcher import description_words
from commons.domain.observations import (
    MAX_COMMAND_LENGTH,
    MAX_TOKENS,
    DocLookup,
    TaskCost,
    ToolUse,
    command_tail,
    is_test_command,
    observed_exit_code,
    ran_tests,
)
from commons.domain.prompts import PromptVersion
from commons.domain.recoveries import CaptureConfig, CaptureStatus, CaptureWindow
from commons.domain.reporters import PrivacyDefault
from commons.domain.retries import CommandRun, fixed_failing_command, without_heredocs
from commons.domain.shell_changes import UNKNOWN_FILE, env_changes, written_files
from commons.domain.survival import SurvivalVerdict, fix_lines
from commons.domain.test_results import parse_test_results
from commons.domain.usage import (
    ArtifactFrequencies,
    Evidence,
    UseObservation,
    is_prose,
    observe_use,
    quote_match,
)
from commons.privacy.command_runs import program_words, shared_command_run
from commons.privacy.environment import (
    generalize_environment,
    package_name,
    public_names,
    shared_libraries,
)
from commons.privacy.error_signatures import error_signature, shared_signature
from commons.privacy.keyed import keyed_hash
from commons.privacy.redaction import scrub
from commons.privacy.test_ids import TEST_ID_KEYS, shared_test_run
from commons.service import agent_text, capture, contributors, hooks, survival
from commons.service.environments import registry_packages
from commons.service.hook_install import commons_executable
from commons.service.hooks import StopResult
from commons.service.identity import (
    configured_capture,
    configured_injection,
    configured_test_runners,
    current_reporter,
    read_config,
)
from commons.service.injection import inject_for_session
from commons.service.local_state import (
    append_spool,
    bind_lower_privacy_mode,
    bind_privacy_mode,
    bound_privacy_mode,
    cached_frequencies,
    cached_libraries,
    cached_public_packages,
    claim_refresh,
    count_skipped_injection,
    drop_to_entry_owed,
    install_key,
    owe_drop_to_entry,
    prune_spools,
    read_spool,
    save_frequencies,
    save_libraries,
    save_public_packages,
    session_salt,
    state_dir,
)
from commons.store.connection import Connection
from commons.store.recoveries import finish_capture
from commons.store.searches import privacy_mode
from commons.store.task_events import TaskRetrieval

CLOCK_SKEW = timedelta(seconds=5)
BLAME_TIMEOUT = 10  # seconds; PostToolUse allows 30


class HookBackend(capture.CaptureStore, Protocol):
    """Where derived observations go, and the store a capture fork works with."""

    def session_start(self, session_id: str, model: str | None, prompt: PromptVersion) -> UUID:
        """Create or resume the session's task, recording the hook version it shows."""
        ...

    def tool_use(
        self,
        session_id: str,
        test_run: dict[str, object] | None,
        file_change: dict[str, object] | None,
        doc_lookup: DocLookup | None = None,
        command_run: dict[str, object] | None = None,
        env_change: dict[str, object] | None = None,
    ) -> None:
        """Store one tool call's derived observations."""
        ...

    def retrievals(self, session_id: str) -> list[TaskRetrieval]:
        """Entries retrieved in the session's task."""
        ...

    def stop(
        self,
        session_id: str,
        model: str | None,
        used: dict[UUID, UseObservation],
        cost: dict[UUID, TaskCost],
        *,
        fixed_failing_command: bool | None = None,
    ) -> StopResult | None:
        """Record the turn's observations."""
        ...

    def artifact_frequencies(self) -> ArtifactFrequencies:
        """How common each fix artifact is across the store (decision 0036)."""
        ...

    def survival(self, session_id: str, retrieval_id: UUID, verdict: SurvivalVerdict) -> None:
        """Store a retrieval's survival verdict (model H)."""
        ...

    def feedback(self) -> str | None:
        """Return a "since your last session" line, when the store turned that on (0035)."""
        ...

    def prompt(self, session_id: str, prompt: dict[str, object]) -> None:
        """Record that the user submitted a prompt: a task-segment boundary (MIT-953)."""
        ...

    def inject(self, session_id: str, cue: Cue) -> str | None:
        """Return what a push path shows for the cue, rendered by the store, or None."""
        ...

    def drop_to_entry(self, session_id: str) -> None:
        """Record the full_trace session as entry mode: it touched others' code (MIT-1026)."""
        ...


class LocalBackend:
    """Write straight to the database (local mode)."""

    def __init__(self, connection: Callable[[], AbstractContextManager[Connection]]) -> None:
        """Open a connection per call with `connection`."""
        self._connection = connection

    def session_start(self, session_id: str, model: str | None, prompt: PromptVersion) -> UUID:
        """Create or resume the session's task; store the hook version with its surfaces.

        The task's privacy mode goes with the binding, as a hosted one does, for `others_code`.
        """
        with self._connection() as conn:
            task_id = hooks.session_start(conn, session_id, model, prompt=prompt)
            mode = privacy_mode(conn, current_reporter(conn), task_id)
        bind_lower_privacy_mode(session_id, mode)
        return task_id

    def tool_use(
        self,
        session_id: str,
        test_run: dict[str, object] | None,
        file_change: dict[str, object] | None,
        doc_lookup: DocLookup | None = None,
        command_run: dict[str, object] | None = None,
        env_change: dict[str, object] | None = None,
    ) -> None:
        """Store one tool call's derived observations."""
        with self._connection() as conn:
            if env_change is not None:
                hooks.record_env_change(conn, session_id, env_change)
            hooks.record_tool_use(conn, session_id, test_run, file_change, doc_lookup, command_run)

    def retrievals(self, session_id: str) -> list[TaskRetrieval]:
        """Entries retrieved in the session's task."""
        with self._connection() as conn:
            return hooks.retrievals_to_judge(conn, session_id)

    def stop(
        self,
        session_id: str,
        model: str | None,
        used: dict[UUID, UseObservation],
        cost: dict[UUID, TaskCost],
        *,
        fixed_failing_command: bool | None = None,
    ) -> StopResult | None:
        """Record the turn's observations."""
        with self._connection() as conn:
            seen = hooks.TurnSeen(
                cost=cost,
                fixed_failing_command=fixed_failing_command is True,
                capture=configured_capture().for_session(session_id),
            )
            return hooks.finish_turn(conn, session_id, model, used, seen)

    def claim_forks(self, session_id: str, config: CaptureConfig) -> list[UUID]:
        """Mark the session's new recoveries `forked`, as the day's budget allows."""
        with self._connection() as conn:
            return capture.claim(conn, session_id, config)

    def begin_capture(self, recovery_id: UUID) -> capture.ForkStart | None:
        """Record that a fork starts on the recovery; return its window and prompt version."""
        with self._connection() as conn:
            return capture.begin(conn, recovery_id)

    def finish_capture(
        self, recovery_id: UUID, capture_task: UUID, cost: dict[str, object], *, failed: bool
    ) -> CaptureStatus:
        """Record the fork's outcome from what it proposed under `capture_task`."""
        with self._connection() as conn:
            return finish_capture(conn, recovery_id, capture_task, cost, failed=failed)

    def fork_server(self) -> dict[str, object]:
        """Return this install's stdio MCP server with the fork's tools, on its environment."""
        return {
            "command": str(commons_executable().with_name("commons-mcp")),
            "args": ["--capture"],
        }

    def artifact_frequencies(self) -> ArtifactFrequencies:
        """Count artifacts across the store's approved fixes."""
        with self._connection() as conn:
            return hooks.artifact_frequencies(conn)

    def survival(self, session_id: str, retrieval_id: UUID, verdict: SurvivalVerdict) -> None:
        """Store a retrieval's survival verdict (model H)."""
        with self._connection() as conn:
            hooks.record_survival(conn, session_id, retrieval_id, verdict)

    def feedback(self) -> str | None:
        """Ask the local store for a feedback line (off unless enabled here)."""
        with self._connection() as conn:
            return contributors.session_feedback(conn)

    def prompt(self, session_id: str, prompt: dict[str, object]) -> None:
        """Record that the user submitted a prompt: its hash and time only."""
        with self._connection() as conn:
            hooks.record_prompt(conn, session_id, prompt)

    def inject(self, session_id: str, cue: Cue) -> str | None:
        """Decide and log the injection on the local store, with this machine's config."""
        with self._connection() as conn:
            shown = inject_for_session(conn, session_id, cue, configured_injection())
        return None if shown is None else shown.text

    def drop_to_entry(self, session_id: str) -> None:
        """Record the full_trace session as entry mode: it touched others' code (MIT-1026)."""
        with self._connection() as conn:
            hooks.session_drops_to_entry(conn, session_id)


# Test-run fields sent beside `test_run`, under these body keys.
_BESIDE_TEST_RUN = {"at": "test_run_at", "error_signature": "test_run_error_signature"}
_BESIDE_COMMAND_RUN = {
    "description_words": "description_words",
    "scopes": "command_scopes",
    "setup": "command_setup",
    "target": "command_target",
}


class RemoteBackend:
    """Post derived observations to a hosted server's hook API (decision 0018)."""

    def __init__(self, client: httpx2.Client) -> None:
        """Use `client`, already pointed at the server with the API key."""
        self._client = client

    def _post(
        self, step: str, body: dict[str, Any], timeout: float | None = None
    ) -> dict[str, Any]:
        wait = httpx2.USE_CLIENT_DEFAULT if timeout is None else timeout
        # build_request, not post(timeout=...): Starlette's TestClient refuses a timeout there.
        request = self._client.build_request("POST", f"/api/hooks/{step}", json=body, timeout=wait)
        response = self._client.send(request)
        if response.status_code == httpx2.codes.UNAUTHORIZED:
            reason = _error_message(response) or "unknown API key"
            msg = f"The hosted server rejected the API key ({reason}). Run `commons join` again."
            raise NotInitializedError(msg)
        if response.status_code == httpx2.codes.FORBIDDEN:
            raise NotPermittedError(response.json()["error"]["message"])
        if response.status_code == httpx2.codes.TOO_MANY_REQUESTS:
            wait = int(response.headers.get("retry-after", "60"))
            raise RateLimitedError(response.json()["error"]["message"], wait)
        response.raise_for_status()
        result: dict[str, Any] = response.json()
        return result

    def ping(self) -> str | None:
        """Check the server accepts the key; return its scope (None from older servers)."""
        scope = self._post("ping", {}).get("scope")
        return scope if isinstance(scope, str) else None

    def session_start(self, session_id: str, model: str | None, prompt: PromptVersion) -> UUID:
        """Create or resume the session's task; keep its privacy mode with the binding.

        Only the hook version's short hash goes up: the server names it from the hook texts
        it knows (MIT-609), never from us.
        """
        body = {"session_id": session_id, "model": model, "prompt_hash": prompt.hash[:12]}
        started = self._post("session-start", body)
        mode = started.get("privacy_mode")
        bind_lower_privacy_mode(session_id, mode if isinstance(mode, str) else None)
        return UUID(started["task_id"])

    def tool_use(
        self,
        session_id: str,
        test_run: dict[str, object] | None,
        file_change: dict[str, object] | None,
        doc_lookup: DocLookup | None = None,
        command_run: dict[str, object] | None = None,
        env_change: dict[str, object] | None = None,
    ) -> None:
        """Store one tool call's derived observations."""
        # Older servers refuse unknown keys in these two, so a subagent's id goes beside them,
        # and so does the tool that made a file change (MIT-1033).
        agent = (command_run or file_change or env_change or {}).get("agent_id")
        file_change, command_run = _without_agent(file_change), _without_agent(command_run)
        body: dict[str, Any] = {
            "session_id": session_id,
            "test_run": test_run,
            "file_change": file_change,
        }
        body |= _beside_changes(file_change, env_change)
        if test_run is not None:
            # Older servers accept exactly {command, exit_code} in test_run, so the run's
            # time and error signature go beside it, where they don't look.
            body["test_run"] = {k: v for k, v in test_run.items() if k not in _BESIDE_TEST_RUN}
            body.update(_beside_test_run(test_run, bound_privacy_mode(session_id)))
        if test_run is not None and "tests_truncated" in test_run:
            # Test ids go beside the run too, as the server keeps them in this mode (MIT-944).
            keys = (*TEST_ID_KEYS, "tests_truncated")
            body["test_run"] = {k: v for k, v in body["test_run"].items() if k not in keys}
            if (secret := install_key()) is not None:  # no whole key: the ids stay here
                shared = shared_test_run(test_run, bound_privacy_mode(session_id), secret)
                body["test_results"] = {k: shared[k] for k in keys}
        if doc_lookup is not None:  # servers from before MIT-622 never see the key
            if bound_privacy_mode(session_id) != "full_trace":  # the query stays here (0016)
                doc_lookup = replace(doc_lookup, query=None)
            body["doc_lookup"] = asdict(doc_lookup)
        # Servers from before MIT-942 never read the key; with no whole install key, no run.
        if command_run is not None and (secret := install_key()) is not None:
            body.update(_command_run_fields(session_id, command_run, secret))
        if agent is not None:
            body["agent_id"] = agent
        self._post("tool-use", body)

    def retrievals(self, session_id: str) -> list[TaskRetrieval]:
        """Entries retrieved in the session's task."""
        items = self._post("retrievals", {"session_id": session_id})["retrievals"]
        return [
            TaskRetrieval(
                retrieval_id=UUID(item["retrieval_id"]),
                entry_id=UUID(item["entry_id"]),
                fix=item["fix"],
                retrieved_at=datetime.fromisoformat(item["retrieved_at"]),
                reported=item["reported"],
                quoted_change=item.get("quoted_change"),  # absent from servers before MIT-962
                anchors=item.get("anchors", []),  # absent from servers before MIT-959
                shown_at=datetime.fromisoformat(item["shown_at"]) if item.get("shown_at") else None,
            )
            for item in items
        ]

    def stop(
        self,
        session_id: str,
        model: str | None,
        used: dict[UUID, UseObservation],
        cost: dict[UUID, TaskCost],
        *,
        fixed_failing_command: bool | None = None,
    ) -> StopResult | None:
        """Record the turn's observations, with when matched work happened (0036).

        `fixed_failing_command` is sent only when the hook observed it (None: not observed,
        the default); servers from before MIT-652 ignore it, as they ignore any key they
        don't read.
        """
        body: dict[str, Any] = {
            "session_id": session_id,
            "model": model,
            "used": {str(retrieval): seen.used for retrieval, seen in used.items()},
            "matched_at": {
                str(retrieval): seen.matched_at.isoformat() if seen.matched_at else None
                for retrieval, seen in used.items()
            },
            "quote_match": {
                str(retrieval): seen.quote_match
                for retrieval, seen in used.items()
                if seen.quote_match is not None
            },
            "anchors_at": {
                str(retrieval): seen.anchors_at.isoformat() if seen.anchors_at else None
                for retrieval, seen in used.items()
                if seen.anchors_checked
            },
            "cost": {
                str(retrieval): {
                    "tokens_in": spent.tokens_in,
                    "tokens_out": spent.tokens_out,
                    "wall_clock_seconds": spent.wall_clock_seconds,
                }
                for retrieval, spent in cost.items()
            },
        }
        if fixed_failing_command is not None:
            body["fixed_failing_command"] = fixed_failing_command
        # Servers before MIT-945 ignore it; the fork's own settings stay here.
        body["capture"] = configured_capture().for_session(session_id).shared()
        result = self._post("stop", body)
        if result["task_id"] is None:
            return None
        return StopResult(
            UUID(result["task_id"]),
            [UUID(e) for e in result["unreported"]],
            fixed_failing_tests=bool(result.get("fixed_failing_tests")),
            searched=bool(result.get("searched")),
            nudge=result.get("nudge") if isinstance(result.get("nudge"), str) else None,
            fixed_test_ids=frozenset(result.get("fixed_test_ids") or ()),  # since MIT-944
        )

    def claim_forks(self, session_id: str, config: CaptureConfig) -> list[UUID]:
        """Have the server mark the session's new recoveries `forked`; none from older servers."""
        body = {
            "session_id": session_id,
            "capture": {
                "max_forks_per_day": config.max_forks_per_day,
                "min_attempts": config.min_attempts,
            },
        }
        try:
            claimed = self._post("capture-claim", body)["recoveries"]
        except httpx2.HTTPError:  # a server from before MIT-1021, or unreachable: no fork
            return []
        return [UUID(item) for item in claimed]

    def begin_capture(self, recovery_id: UUID) -> capture.ForkStart | None:
        """Fetch the window, prompt version and tool names; the server records the fork's start.

        Only data comes back: `capture.render` builds the prompt from this client's own text,
        or refuses. A server that sends no version (one from before MIT-1037 sends its own
        prompt, which is never used) gets no fork. Such a server requires a capture task id, so
        a throwaway one is sent; this release ignores it.
        """
        body = {"recovery_id": str(recovery_id), "capture_task_id": str(uuid4())}
        result = self._post("capture-begin", body)
        window = result["window"]
        if window is None:
            return None
        search, propose = result["tools"]
        return capture.ForkStart(
            CaptureWindow(
                window["session_id"],
                window["check_kind"],
                int(window["attempts"]),
                datetime.fromisoformat(window["first_failed_at"]),
                datetime.fromisoformat(window["passed_at"]),
                window["command"],
                tuple(window["errors"]),
                window["model"],
            ),
            str(result.get("prompt_version") or ""),
            (str(search), str(propose)),
        )

    def finish_capture(
        self, recovery_id: UUID, capture_task: UUID, cost: dict[str, object], *, failed: bool
    ) -> CaptureStatus:
        """Have the server record the fork's outcome from what it proposed there."""
        body = {
            "recovery_id": str(recovery_id),
            "capture_task_id": str(capture_task),
            "cost": cost,
            "failed": failed,
        }
        status: CaptureStatus = self._post("capture-finish", body)["status"]
        return status

    def fork_server(self) -> dict[str, object]:
        """Return the local proxy to the server's MCP endpoint (`commons-mcp --fork-proxy`).

        It reads the server and key from this machine's config, so the key is in no file the
        fork is given, and it scrubs what the copy sends first (`capture.outgoing`).
        """
        mcp = commons_executable().with_name("commons-mcp")
        return {"command": str(mcp), "args": ["--fork-proxy"]}

    def survival(self, session_id: str, retrieval_id: UUID, verdict: SurvivalVerdict) -> None:
        """Send a retrieval's survival verdict (model H): its three values only."""
        body = {
            "session_id": session_id,
            "retrieval_id": str(retrieval_id),
            "landed": verdict.landed,
            "reverted": verdict.reverted,
            "survived_days": verdict.survived_days,
        }
        self._post("survival", body)

    def feedback(self) -> str | None:
        """Ask the server for a feedback line; None from servers without it."""
        try:
            line = self._post("feedback", {}).get("line")
        except httpx2.HTTPError:
            return None
        return line if isinstance(line, str) else None

    def prompt(self, session_id: str, prompt: dict[str, object]) -> None:
        """Send that the user submitted a prompt: its hash and time only."""
        self._post("prompt", {"session_id": session_id, **prompt})

    def inject(self, session_id: str, cue: Cue) -> str | None:
        """Have the server decide and render the injection, under this machine's config.

        A push must never hold the agent up: past INJECT_TIMEOUT it is skipped and counted.
        The SessionStart index is off here unless the config turns it on (DESIGN.md §5's
        defaults), and the cue is cut to what the session's privacy mode lets leave (MIT-994).
        """
        injection = read_config().get("injection")
        if cue.path == "session_index" and not (
            isinstance(injection, dict) and "session_index" in injection
        ):
            return None
        shared = self._shared_cue(cue, bound_privacy_mode(session_id))
        if shared is None:
            return None
        body = {
            "session_id": session_id,
            "path": shared.path,
            "query": shared.query,
            "environment": shared.environment,
            "signature": shared.signature,
            "check": shared.check,
            "injection": injection,
        }
        try:
            context = self._post("inject", body, INJECT_TIMEOUT).get("context")
        except httpx2.TimeoutException:
            count_skipped_injection(cue.path)
            return None
        return context if isinstance(context, str) else None

    def drop_to_entry(self, session_id: str) -> None:
        """Tell the server the full_trace session touched others' code: entry mode from now on."""
        self._post("drop-to-entry", {"session_id": session_id})

    def _shared_cue(self, cue: Cue, mode: PrivacyDefault) -> Cue | None:
        """Return the cue as `mode` lets it leave, or None if nothing of it may.

        Local sends nothing. Libraries keep only plain version specs, and outside full_trace
        only public names; the index's query is those names. Only full_trace sends a cue's
        text as it is; every other mode sends only what `_entry_query` allows (MIT-1007).
        """
        if mode == "local":
            return None
        full = mode == "full_trace"
        environment = dict(cue.environment or {})
        libraries = environment.pop("libraries", None)
        kept: dict[str, str] = {}
        if isinstance(libraries, dict) and libraries:
            kept = shared_libraries(libraries, None if full else self.public_packages())
        if kept:
            environment["libraries"] = kept
        if cue.path == "session_index":
            query = " ".join(kept) or None
        else:
            query = cue.query if full else _entry_query(cue)
        if query is None:
            return None
        check = cue.check if full else None  # a whole command key
        return replace(cue, query=query, environment=environment or None, check=check)

    def public_packages(self) -> frozenset[str]:
        """Return the names both this store and the registries call public, each fetched daily.

        The store's list is cached under its own URL and can only narrow the client's own, so
        no store can widen what leaves for itself or another (MIT-1003).
        """
        store = str(self._client.base_url)
        names = cached_public_packages(store)
        if names is None:
            try:
                sent = self._post("public-packages", {}, INJECT_TIMEOUT).get("names")
            except httpx2.HTTPError:  # older servers, or slow: no library name leaves
                return frozenset()
            if (names := public_names(sent)) is None:
                return frozenset()
            save_public_packages(store, names)
        return names & registry_names() if names else names

    def mine(self) -> list[dict[str, Any]]:
        """Return the key holder's entries, from the server (`commons mine`)."""
        entries: list[dict[str, Any]] = self._post("mine", {})["entries"]
        return entries

    def delete_mine(self, entry_id: UUID | None) -> int:
        """Erase one of the key holder's entries, or all of them (`commons delete-mine`)."""
        body: dict[str, Any] = {"all": True} if entry_id is None else {"entry_id": str(entry_id)}
        try:
            deleted: int = self._post("delete-mine", body)["deleted"]
        except httpx2.HTTPStatusError as error:
            if error.response.status_code != httpx2.codes.BAD_REQUEST:
                raise
            raise InvalidInputError(_error_message(error.response) or "refused") from error
        return deleted

    def similar(self, text: str) -> list[tuple[str, float]]:
        """Return the server's live entries most like `text` (for imports, decision 0031)."""
        items = self._post("similar", {"text": text})["similar"]
        return [(str(item["entry_id"]), float(item["score"])) for item in items]

    def import_entry(self, entry: dict[str, Any], origin: dict[str, Any]) -> str:
        """Propose a local entry on the server; return the new entry's id."""
        result = self._post("import", {"entry": entry, "imported_from": origin})
        return str(result["entry_id"])

    def artifact_frequencies(self) -> ArtifactFrequencies:
        """Fetch artifact counts from the server, at most once a day; empty if unavailable."""
        if (cached := cached_frequencies()) is not None:
            return cached
        try:
            result = self._post("artifact-frequencies", {})
        except httpx2.HTTPError:
            return ArtifactFrequencies()  # older servers: equal weights, generic tokens still 0
        frequencies = ArtifactFrequencies(int(result["entries"]), dict(result["counts"]))
        save_frequencies(frequencies)
        return frequencies


def _entry_query(cue: Cue) -> str | None:
    """Return what of a cue's text may leave outside full_trace; None if the cue may not leave.

    Deny by default: a failure sends its error type (its template can hold paths and hosts),
    an install its program and subcommand. A prompt (the user's words), an edit (a file path)
    and any path added later send nothing. Stop and compaction carry no text: the server
    finds their cue in the store.
    """
    if cue.path in {"stop", "compaction"}:
        return ""
    if cue.path in {"failure", "test_output"}:
        return cue.error_type or None
    if cue.path == "install":
        return program_words(cue.query) or None
    return None


def _command_run_fields(
    session_id: str, command_run: dict[str, object], secret: bytes
) -> dict[str, object]:
    """Return a command run's body fields as the session's privacy mode keeps them.

    Outside full_trace the key goes as a keyed hash, the description not at all (MIT-983).
    Older servers check command_run's keys exactly, so the description's word hashes go
    beside it (MIT-946), and so do its scopes and setup hashes (MIT-1033).
    """
    run = {k: v for k, v in command_run.items() if k not in _BESIDE_COMMAND_RUN}
    mode = bound_privacy_mode(session_id)
    fields: dict[str, object] = {"command_run": shared_command_run(run, mode, secret)}
    for key, beside in _BESIDE_COMMAND_RUN.items():
        if key in command_run:
            fields[beside] = command_run[key]
    return fields


def _beside_test_run(test_run: dict[str, object], mode: PrivacyDefault) -> dict[str, object]:
    """Return a run's time and error signature, the signature as the mode lets it leave."""
    beside = {_BESIDE_TEST_RUN[k]: v for k, v in test_run.items() if k in _BESIDE_TEST_RUN}
    if isinstance(found := beside.get("test_run_error_signature"), dict):
        beside["test_run_error_signature"] = shared_signature(found, mode)
    return beside


def _beside_changes(
    file_change: dict[str, object] | None, env_change: dict[str, object] | None
) -> dict[str, object]:
    """Return a Bash call's change fields as body fields older servers ignore (MIT-1033)."""
    fields: dict[str, object] = {}
    if file_change is not None and "tool" in file_change:
        fields["file_change"] = {k: v for k, v in file_change.items() if k != "tool"}
        fields["file_change_tool"] = file_change["tool"]
    if env_change is not None:
        fields["env_change"] = _without_agent(env_change)
    return fields


def _without_agent(record: dict[str, object] | None) -> dict[str, object] | None:
    return None if record is None else {k: v for k, v in record.items() if k != "agent_id"}


def remote_client(url: str, key: str) -> httpx2.Client:
    """Return an HTTP client for a hosted server, authenticated with the API key."""
    return httpx2.Client(
        base_url=url, headers={"authorization": f"Bearer {key}"}, timeout=REMOTE_TIMEOUT
    )


REMOTE_TIMEOUT = 10.0
INJECT_TIMEOUT = 1.5  # seconds; a push arrives while the agent waits on its tool call
REGISTRIES = "registries"  # the client's own public list's cache, beside each store's


def registry_names() -> frozenset[str]:
    """Return the registries' top lists as this client last fetched them; empty until it has.

    The download (about 1.3 MB) never runs inside a hook, which the agent waits on: a missing
    or day-old cache starts a detached refresh and this cue shares no library name (MIT-1003).
    """
    if (cached := cached_public_packages(REGISTRIES)) is not None:
        return cached
    if claim_refresh(REGISTRIES):
        launch_registry_refresh()
    return frozenset()


def launch_registry_refresh() -> None:
    """Run refresh_registries in the background; the hook doesn't wait for it.

    Hooks run in the user's project, and `python -m` puts the working directory first on
    sys.path, so a checkout with its own `commons/` package would run its code: hence `-I`
    (isolated mode) and a working directory of our own.
    """
    here = state_dir()
    here.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(
        [sys.executable, "-I", "-m", "commons.service.hook_client"],
        cwd=here,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def refresh_registries() -> None:
    """Fetch the registries' top lists into this client's cache, for registry_names."""
    save_public_packages(REGISTRIES, frozenset(registry_packages()))


def on_session_start(
    backend: HookBackend, session_id: str, model: str | None, prompt: PromptVersion
) -> UUID:
    """Prune old spools, then create or resume the task with the hook version it shows.

    A drop to entry the store has not acknowledged is sent again (MIT-1038).
    """
    prune_spools()
    task_id = backend.session_start(session_id, model, prompt)
    _send_owed_drop(backend, session_id)
    return task_id


def on_tool_use(backend: HookBackend, use: ToolUse) -> None:
    """Spool scrubbed text locally; send only derived runs, file hashes and doc lookups.

    A failed test run carries its output's error signature, never the output.

    A Bash call sends its command's key (MIT-942), and the test run when it ran tests; the
    command and the agent's description of it are spooled, and the description goes up only
    toward full_trace, which the backend enforces. A test run's output is read for its summary
    and test ids, which leave the machine hashed outside full_trace (MIT-944). A doc lookup is
    not spooled: its library and redacted query go to the backend, which keeps the query only
    in full_trace mode. A hosted backend sends the query only when the session's task is
    full_trace. A full_trace session that reads or edits code git blame gives to someone else
    is entry mode from that call on (MIT-1026): Read, Edit, Write, MultiEdit, NotebookEdit,
    and Grep when its path is one file. A read through Bash (`cat`, `sed -n`, `grep`) or a Grep
    over a folder is not checked: its paths are in free text, so the session stays full_trace.
    The drop is owed until the store acknowledges it, and sent again on each later call.
    """
    full_trace = bound_privacy_mode(use.session_id) == "full_trace"
    if use.file_path and full_trace and others_code(Path(use.file_path)):
        bind_privacy_mode(use.session_id, "entry")  # this machine sends less at once
        owe_drop_to_entry(use.session_id, owed=True)
    if use.command is not None:
        append_spool(use.session_id, _command_record(use))
    where = {"path": use.file_path} if use.file_path else {}
    if use.new_text is not None:
        append_spool(use.session_id, {"tool": use.tool_name, "text": scrub(use.new_text), **where})
    if use.old_text:
        append_spool(
            use.session_id, {"tool": use.tool_name, "removed": scrub(use.old_text), **where}
        )
    test_run, command_run = _runs(use) if use.command is not None else (None, None)
    file_change, env_change = _file_change(use), _env_change(use)
    lookup = _scrubbed(use.doc_lookup)
    parts = (test_run, command_run, file_change, lookup, env_change)
    _send_owed_drop(backend, use.session_id)  # after the local spool, before anything else
    if any(part is not None for part in parts):
        backend.tool_use(use.session_id, test_run, file_change, lookup, command_run, env_change)


def _send_owed_drop(backend: HookBackend, session_id: str) -> None:
    """Send the session's owed drop to entry; it stays owed until the store acknowledges it."""
    if drop_to_entry_owed(session_id):
        backend.drop_to_entry(session_id)  # a failure propagates: the hook logs it, owed stays
        owe_drop_to_entry(session_id, owed=False)


def others_code(file: Path) -> bool:
    """Say whether git blame gives any line of `file` to someone other than the user.

    The user is the repo's `user.email`; uncommitted lines are theirs. Symlinks are followed
    first, so a link is judged by its target in the target's repo. A file outside a repo, or
    one git lists as untracked, is not others' code. Every other doubt fails closed
    (MIT-1038): a repo whose top level another user owns or git won't read safely
    (`survival.run_git`: a partial clone), a blame that fails or runs out of time, or a
    symlink loop. A session never stays full_trace because blame could not clear the file.
    """
    try:
        file = _as_listed(file.resolve())  # blame and ls-files both get the folder's spelling
    except (OSError, RuntimeError):  # 3.11 and 3.12 raise RuntimeError on a symlink loop
        return True
    folder = file.parent
    # A filesystem walk, so git never runs in an unsafe repo; run_git checks who owns `top`.
    parents = (folder, *folder.parents) if folder.is_dir() else ()
    top = next((path for path in parents if (path / ".git").exists()), None)
    return top is not None and _blamed_on_others(file, top)


def _blamed_on_others(file: Path, top: Path) -> bool:
    """Blame `file` in the repo at `top`; True unless every line is the user's or it's untracked."""
    try:
        blame = survival.run_git(
            top, lambda env: _blame(file, env), raise_timeout=True, timeout=BLAME_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        return True
    if blame is None:  # not in HEAD, git failed, or git declined: only "untracked" clears it
        # The repo's own config can make blame fail on purpose (`blame.ignoreRevsFile`), so the
        # file must be untracked by git's account and absent from HEAD; git failing fails closed.
        listed = survival.run_git(top, lambda env: _list_file(file, env)) or ""
        in_head = survival.run_git(top, lambda env: _in_head(file, env))
        return listed.strip() != file.name or in_head != ""
    user = survival.run_git(
        top,
        lambda env: subprocess.run(
            ["/usr/bin/env", "git", "config", "user.email"],
            cwd=file.parent,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=BLAME_TIMEOUT,
        ),
    )
    # Porcelain puts file lines after a tab, so only headers start with "author-mail ".
    authors = {
        line.removeprefix("author-mail ").lower()
        for line in blame.splitlines()
        if line.startswith("author-mail ")
    }
    return bool(authors - {f"<{(user or '').strip().lower()}>", "<not.committed.yet>"})


def _blame(file: Path, env: dict[str, str]) -> "subprocess.CompletedProcess[str]":
    """Run `git blame --porcelain` on the file; its name goes through env, never the argv.

    It blames HEAD with textconv off: the working tree would run the repo's own clean filter
    and textconv. Uncommitted lines then get no author, which keeps them the user's.
    """
    return subprocess.run(
        ["/bin/sh", "-c", 'exec git blame --porcelain --no-textconv HEAD -- "$COMMONS_BLAME_FILE"'],
        cwd=file.parent,
        env={**env, "COMMONS_BLAME_FILE": file.name},
        capture_output=True,
        text=True,
        check=False,
        timeout=BLAME_TIMEOUT,
    )


def _as_listed(file: Path) -> Path:
    """Name the file the way its folder lists it: on a case-insensitive disk `A.py` is `a.py`.

    Git matches the name it is given, so a wrongly cased name of a tracked file would look
    untracked; the folder's own spelling of the same file closes that gap.
    """
    try:
        entries = list(file.parent.iterdir())
    except OSError:
        return file
    folded = file.name.casefold()
    for entry in entries:
        try:
            if entry.name.casefold() == folded and entry.samefile(file):
                return entry
        except OSError:  # gone, or the asked-for name doesn't exist (a case-sensitive disk)
            continue
    return file


def _in_head(file: Path, env: dict[str, str]) -> "subprocess.CompletedProcess[str]":
    """List the file if HEAD has it: empty output means HEAD doesn't (a failure is None)."""
    return subprocess.run(
        [
            "/bin/sh",
            "-c",
            'exec git --literal-pathspecs ls-tree --name-only HEAD -- "$COMMONS_BLAME_FILE"',
        ],
        cwd=file.parent,
        env={**env, "COMMONS_BLAME_FILE": file.name},
        capture_output=True,
        text=True,
        check=False,
        timeout=BLAME_TIMEOUT,
    )


def _list_file(file: Path, env: dict[str, str]) -> "subprocess.CompletedProcess[str]":
    """List the file only if git calls it untracked (MIT-1038): naming it is the only pass.

    `--others` names it only when it is not tracked; any other answer (tracked, an error, a
    name git doesn't match) fails closed.
    """
    return subprocess.run(
        [
            "/bin/sh",
            "-c",
            'exec git --literal-pathspecs ls-files --others -- "$COMMONS_BLAME_FILE"',
        ],
        cwd=file.parent,
        env={**env, "COMMONS_BLAME_FILE": file.name},
        capture_output=True,
        text=True,
        check=False,
        timeout=BLAME_TIMEOUT,
    )


def _file_change(use: ToolUse) -> dict[str, object] | None:
    """Hash an edit's path and new text; a subagent's edits carry its id (MIT-945).

    A Bash command that writes files is one change (MIT-1033): its paths (or a stand-in when
    one is unknown) and its text, hashed with this install's key, marked as Bash's.
    """
    change: dict[str, object]
    if use.command is not None:
        secret = _bash_key(use)
        written = written_files(use.command) if secret is not None else []
        if secret is None or not written:
            return None
        paths = UNKNOWN_FILE if UNKNOWN_FILE in written else "\n".join(sorted(set(written)))
        change = {
            "path_sha256": keyed_hash(paths, secret),
            "content_sha256": keyed_hash(use.command, secret),
            "tool": "Bash",
        }
    elif use.file_path is None or use.new_text is None:
        return None
    else:
        change = {"path_sha256": _sha256(use.file_path), "content_sha256": _sha256(use.new_text)}
    if use.agent_id is not None:
        change["agent_id"] = use.agent_id
    return change


def _env_change(use: ToolUse) -> dict[str, object] | None:
    """Hash the commands of a Bash call that change the environment (MIT-1033)."""
    secret = _bash_key(use)
    changes = env_changes(use.command or "") if secret is not None else []
    if secret is None or not changes:
        return None
    change: dict[str, object] = {"change_sha256": keyed_hash("\n".join(changes), secret)}
    if use.agent_id is not None:
        change["agent_id"] = use.agent_id
    return change


def _bash_key(use: ToolUse) -> bytes | None:
    """Return the install key for a Bash call that ran; a refused one (no exit code) did nothing."""
    if use.command is None or use.exit_code is None:
        return None
    return install_key()


def _runs(use: ToolUse) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    """Return a Bash call's test run (None unless tests ran with a known result) and command run.

    The command run is None when this install has no whole key to hash its key with.

    The exit code is the call's check's (`check_exit_code`, MIT-1040): a test runner's summary
    read past a masking pipe, unknown where the shell's code may be another command's. Both
    carry this machine's clock, the one `matched_at` uses.
    """
    command = use.command or ""
    at = datetime.now(UTC).isoformat()
    runners = configured_test_runners()
    is_test = is_test_command(without_heredocs(command), runners)
    code = check_exit_code(command, use.exit_code, use.output or "", runners, has_error=_errs)
    test_run: dict[str, object] | None = None
    if is_test and code is not None:
        test_run = {"command": scrub(command_tail(command)), "exit_code": code, "at": at}
        found = error_signature(use.output or "") if code != 0 else None
        if found is not None:
            test_run["error_signature"] = found.as_json()
        tests = parse_test_results(use.output or "", cut=use.output_cut)
        if tests is not None:
            test_run["failed_tests"] = tests.ids("failed", "error")
            test_run["passed_tests"] = tests.ids("passed")
            test_run["tests_truncated"] = tests.truncated
    secret = install_key()
    if secret is None:
        return test_run, None
    key = command_key(command, use.project_dir, runners, secret)
    command_run: dict[str, object] = {
        "key": cut_words(scrub(key), MAX_KEY_LENGTH),  # scrubbed whole, so no secret is cut
        "key_version": KEY_VERSION,
        "exit_code": code,
        "is_test": is_test,
        "at": at,
    }
    if use.description:
        description = scrub(use.description)
        command_run["description_sha256"] = keyed_hash(description, secret)
        command_run["description"] = cut_words(description, MAX_COMMAND_LENGTH)
        # keyed word hashes, in every mode: the matcher's description overlap (MIT-946)
        words = description_words(use.description, session_salt(use.session_id))
        command_run["description_words"] = words
    if use.agent_id is not None:  # a subagent's attempts are tracked apart (MIT-945)
        command_run["agent_id"] = use.agent_id
    # A test run covers only with a failure or a summary of tests run (not `pytest --version`).
    scoped = is_test and (code != 0 or ran_tests(use.output or ""))
    command_run |= _matching_hashes(command, key, runners, secret, is_test=is_test, scoped=scoped)
    return test_run, command_run


def _errs(text: str) -> bool:
    return error_signature(text) is not None


def _matching_hashes(
    command: str, key: str, runners: list[str], secret: bytes, *, is_test: bool, scoped: bool
) -> dict[str, object]:
    """Return what covering runs and changed retries are matched by (MIT-1033).

    The command's setup, a non-test command's target and a test run's scopes, as keyed hashes
    in every privacy mode.
    """

    def hashed(text: str) -> str:
        return keyed_hash(text, secret)[:SHORT_HASH]

    fields: dict[str, object] = {"setup": hashed(f"{command_setup(command, runners)}\n{key}")}
    # A changed version of a failing command joins it by its target; a fix (`npm install`) never.
    target = None if is_test or env_changes(command) else command_target(key)
    if target is not None:
        fields["target"] = hashed(target)
    if scoped:
        fields["scopes"] = [[hashed(s) for s in scope] for scope in target_scopes(key)[:MAX_SCOPES]]
    return fields


def failure_cue(use: ToolUse, *, failed: bool) -> Cue | None:
    """Return the push cue for a failed Bash call, or a test run that failed behind exit 0.

    The cue is the output's error signature: its hash, its type, template and library as the
    text to match, and the locked versions of the libraries the output names. None when the
    call was interrupted, nothing failed, or the output shows no error.
    """
    command, output = use.command, use.output or ""
    if command is None or (failed and use.exit_code is None):
        return None
    if not failed:
        runners = configured_test_runners()
        if not is_test_command(command, runners) or not observed_exit_code(
            command, use.exit_code, output, runners
        ):
            return None
    found = error_signature(output)
    if found is None:
        return None
    template = _PLACEHOLDER.sub(" ", found.message_template)
    query = " ".join(part for part in (found.error_type, template, found.library) if part)
    named = named_libraries(_locked_libraries(use.session_id, use.project_dir), output)
    return Cue(
        "failure" if failed else "test_output",
        query,
        {"libraries": named} if named else None,
        signature=found.hash,
        error_type=found.error_type,
    )


_PLACEHOLDER = re.compile(r"<\w+>")  # what message_template put in place of literal values


def observed_environment(session_id: str, project_dir: str) -> capture.Observed:
    """Return what this machine observed of the session's environment, for its capture fork.

    The OS family (as a shared store generalizes it) and the repo's locked versions, the same
    read the failure push path keeps for the session; never what an agent said.
    """
    found = generalize_environment({"os": platform.system()}, ()).get("os")
    return capture.Observed(
        found if isinstance(found, str) else None,
        _locked_libraries(session_id, project_dir),
        frozenset(package_name(name) for name in repo_libraries(project_dir)),
    )


def _locked_libraries(session_id: str, project_dir: str | None) -> dict[str, str]:
    """Return the repo's locked versions, read on the session's first failure and kept."""
    if (cached := cached_libraries(session_id)) is not None:
        return cached
    locked: dict[str, str] = {}
    root = Path(project_dir) if project_dir else None
    for path in sorted(root.iterdir()) if root is not None and root.is_dir() else []:
        if not is_lockfile(path.name) or not path.is_file():
            continue
        try:
            locked.update(parse_lockfile(path.name, path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError):
            continue  # a malformed lockfile gives no versions, never a failed hook
    save_libraries(session_id, locked)
    return locked


def _command_record(use: ToolUse) -> dict[str, object]:
    """Spool a Bash call's scrubbed text and description; its exit code for the nudge (MIT-652)."""
    record: dict[str, object] = {"tool": use.tool_name, "command": scrub(use.command or "")}
    if use.description:
        record["description"] = scrub(use.description)
    if _observing_commands():
        record["exit_code"] = use.exit_code
    return record


def on_prompt(backend: HookBackend, session_id: str, prompt: str) -> None:
    """Record a prompt as a task-segment boundary; only its hash leaves the machine."""
    at = datetime.now(UTC).isoformat()
    backend.prompt(session_id, {"prompt_sha256": _sha256(prompt), "at": at})


# A PEP 508 requirement's name, then its version spec (extras and markers are dropped).
_REQUIREMENT = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;]*)")


def repo_libraries(project_dir: str | None) -> dict[str, str]:
    """Return the direct dependencies the repo declares, by name, with their version specs.

    Read from pyproject.toml's `[project] dependencies` and package.json's `dependencies` and
    `devDependencies`. shortcut: no lockfiles, so specs not installed versions; swap in the
    lockfile reader once the failure path has one.
    """
    if not project_dir:
        return {}
    root = Path(project_dir)
    try:
        return {**_pyproject_libraries(root / "pyproject.toml"), **_package_libraries(root)}
    except (OSError, ValueError):  # unreadable or malformed manifests: no index, never a crash
        return {}


def _pyproject_libraries(path: Path) -> dict[str, str]:
    project = (
        tomllib.loads(path.read_text(encoding="utf-8")).get("project") if path.is_file() else None
    )
    specs = project.get("dependencies") if isinstance(project, dict) else None
    matches = [
        _REQUIREMENT.match(spec)
        for spec in (specs if isinstance(specs, list) else [])
        if isinstance(spec, str)
    ]
    return {match[1].lower(): match[2].strip() for match in matches if match}


def _package_libraries(root: Path) -> dict[str, str]:
    path = root / "package.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    groups = (
        [data.get(group) for group in ("dependencies", "devDependencies")]
        if isinstance(data, dict)
        else []
    )
    return {
        str(name).lower(): str(spec)
        for named in groups
        if isinstance(named, dict)
        for name, spec in named.items()
    }


def _scrubbed(lookup: DocLookup | None) -> DocLookup | None:
    """Redact secrets from the lookup's query before it leaves the machine."""
    if lookup is None or lookup.query is None:
        return lookup
    return replace(lookup, query=scrub(lookup.query))


def on_stop(
    backend: HookBackend, session_id: str, transcript: str | None, cwd: str | None = None
) -> StopResult | None:
    """Compute `used` from the local spool and cost from the transcript; record the turn.

    Only the derived numbers leave the machine (decision 0016). Used fixes' work in the git
    repo at `cwd` is remembered here, to judge its survival later (model H). Under
    COMMONS_TURN_NUDGE=commands only (an eval condition, MIT-652), so does whether a command
    failed and later worked in this turn: what the spool holds after the last turn's end,
    which this then marks.
    """
    lines = _transcript_lines(Path(transcript)) if transcript else []
    records = read_spool(session_id)
    retried = None
    if _observing_commands():
        retried = fixed_failing_command(_turn_commands(records))
        append_spool(session_id, {TURN_END: True})
    retrieved = backend.retrievals(session_id)
    frequencies = backend.artifact_frequencies() if retrieved else ArtifactFrequencies()
    used = {item.retrieval_id: _observe(item, records, frequencies) for item in retrieved}
    messages = _assistant_usage(lines)
    cost = {
        item.retrieval_id: spent
        for item in retrieved
        if (spent := _cost_after(messages, item.retrieved_at)) is not None
    }
    result = backend.stop(
        session_id, _observed_model(lines), used, cost, fixed_failing_command=retried
    )
    fixes = {
        item.retrieval_id: (
            item.retrieved_at,
            fix_lines(item.fix, _code_written(records, item.retrieved_at), frequencies),
        )
        for item in retrieved
        if used[item.retrieval_id].used in {"yes", "partial"}
    }
    survival.remember(session_id, cwd, fixes)
    if result is not None:
        capture.fork_at_stop(backend, session_id, cwd, configured_capture().for_session(session_id))
    return result


TURN_END = "turn_end"


def _observe(
    item: TaskRetrieval, records: list[dict[str, object]], frequencies: ArtifactFrequencies
) -> UseObservation:
    """Observe what the agent did with the entry after it was retrieved.

    Whether its fix was used, when its anchors were first touched after it was shown (model A)
    and, if the agent quoted a change, whether it was made.
    """
    evidence = _evidence(records, item.retrieved_at)
    shown = _evidence(records, item.shown_at) if item.shown_at else []
    seen = replace(
        observe_use(item.fix, evidence, frequencies),
        anchors_at=anchors_touched_at(item.anchors, shown),
        anchors_checked=True,
    )
    if item.quoted_change is None:
        return seen
    return replace(seen, quote_match=quote_match(item.quoted_change, evidence))


def _observing_commands() -> bool:
    """Whether this hook records exit codes and turn ends: the `commands` turn nudge only."""
    return agent_text.turn_nudge_setting() == "commands"


def _turn_commands(records: list[dict[str, object]]) -> list[CommandRun]:
    """Return the Bash calls spooled since the last turn ended, oldest first.

    Calls spooled before calls carried their exit code have none, and count as unknown.
    """
    ends = [index for index, record in enumerate(records) if record.get(TURN_END)]
    turn = records[ends[-1] + 1 :] if ends else records
    return [
        CommandRun(str(record["command"]), _exit_code(record.get("exit_code")))
        for record in turn
        if "command" in record
    ]


def _exit_code(value: object) -> int | None:
    return value if isinstance(value, int) else None


def _evidence(records: list[dict[str, object]], retrieved_at: datetime) -> list[Evidence]:
    """Commands run, text added, and text removed after the retrieval, oldest first.

    Removed text counts too: a fix often names what to take out.
    """
    after = [record for record in records if _spooled_after(record, retrieved_at)]
    return [
        Evidence(str(part), _time(record.get("at")), _text(record.get("path")))
        for record in after
        for key in ("command", "text", "removed")
        if (part := record.get(key))
    ]


def _code_written(records: list[dict[str, object]], retrieved_at: datetime) -> list[str]:
    """Text written into code (not prose) files after the retrieval."""
    return [
        str(record["text"])
        for record in records
        if "text" in record
        and _spooled_after(record, retrieved_at)
        and not is_prose(_text(record.get("path")))
    ]


def _time(value: object) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _spooled_after(record: dict[str, object], retrieved_at: datetime) -> bool:
    """Whether the agent did this after retrieving the entry: earlier work is not a use (T39).

    The spool's clock is this machine's and the retrieval's is the database's, so allow for
    skew. Records spooled before records carried a time have none, and count.
    """
    at = record.get("at")
    if not isinstance(at, str):
        return True
    return datetime.fromisoformat(at) >= retrieved_at - CLOCK_SKEW


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _transcript_lines(transcript: Path) -> list[dict[str, Any]]:
    """Return the transcript's JSON lines that are objects; none if there is no transcript."""
    if not transcript.exists():
        return []
    lines = []
    for line in transcript.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            lines.append(record)
    return lines


def _observed_model(lines: list[dict[str, Any]]) -> str | None:
    """Return the model of the transcript's last assistant message, if it records one."""
    model = None
    for line in lines:
        message = line.get("message")
        if isinstance(message, dict) and isinstance(message.get("model"), str):
            model = message["model"]
    return model


@dataclass(frozen=True)
class _MessageUsage:
    """One assistant transcript line's token usage."""

    message_id: str | None
    at: datetime
    tokens_in: int
    tokens_out: int


_INPUT_TOKENS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _assistant_usage(lines: list[dict[str, Any]]) -> list[_MessageUsage]:
    """Return the usage of each transcript line that records it, with its time."""
    return [usage for line in lines if (usage := _message_usage(line)) is not None]


def _message_usage(line: dict[str, Any]) -> _MessageUsage | None:
    message = line.get("message")
    at = _transcript_time(line.get("timestamp"))
    if not isinstance(message, dict) or at is None:
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict) or not {"input_tokens", "output_tokens"} <= set(usage):
        return None
    tokens_in = [usage.get(key, 0) for key in _INPUT_TOKENS]
    tokens_out = usage["output_tokens"]
    if not all(_is_count(count) for count in (*tokens_in, tokens_out)):
        return None
    message_id = message.get("id")
    return _MessageUsage(
        message_id if isinstance(message_id, str) else None, at, sum(tokens_in), tokens_out
    )


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _transcript_time(value: object) -> datetime | None:
    """Parse a transcript timestamp; None unless it is an ISO time with a zone."""
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _cost_after(messages: list[_MessageUsage], retrieved_at: datetime) -> TaskCost | None:
    """Return what the task cost after the retrieval; None if no usage is recorded since.

    A message streams over several lines that repeat its id and usage, so each id counts
    once. Allow for skew between this machine's clock and the database's, as for the spool.
    Sums are clamped to what the columns hold: cost is secondary and must never cost `used`.
    """
    after = [message for message in messages if message.at >= retrieved_at - CLOCK_SKEW]
    if not after:
        return None
    seen: set[str] = set()
    counted = []
    for message in after:
        if message.message_id is not None:
            if message.message_id in seen:
                continue
            seen.add(message.message_id)
        counted.append(message)
    last = max(message.at for message in after)
    return TaskCost(
        tokens_in=min(sum(message.tokens_in for message in counted), MAX_TOKENS),
        tokens_out=min(sum(message.tokens_out for message in counted), MAX_TOKENS),
        wall_clock_seconds=max((last - retrieved_at).total_seconds(), 0.0),
    )


def _error_message(response: httpx2.Response) -> str | None:
    try:
        message = response.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return None
    return message if isinstance(message, str) else None


if __name__ == "__main__":  # launch_registry_refresh's detached process
    refresh_registries()
