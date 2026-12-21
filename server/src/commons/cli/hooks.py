"""`commons hook <event>`: Claude Code hook entry points (decisions 0006, 0016).

Hooks must never break the user's session. Every failure is logged to the local state
directory and the hook exits 0 with no output.
"""

import json
import logging
import os
import posixpath
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any, Literal, TextIO
from uuid import UUID

from commons.domain.commands import MAX_KEY_LENGTH, cut_words, planned_install
from commons.domain.errors import NotInitializedError
from commons.domain.injection import Cue
from commons.domain.observations import TIMED_OUT, ToolUse, doc_lookup, exit_code_from_error
from commons.domain.survival import SurvivalVerdict
from commons.privacy.redaction import scrub
from commons.service import agent_text, capture, hook_client, survival
from commons.service.hook_client import HookBackend, LocalBackend, RemoteBackend, remote_client
from commons.service.hooks import StopResult
from commons.service.identity import configured_injection, hosted_server, store_label
from commons.service.local_state import bind_store, bound_store, state_dir
from commons.store.connection import connect

logger = logging.getLogger("commons.hooks")

Payload = dict[str, Any]
HookOutput = dict[str, Any] | None
OUTPUT_TAIL = 4000  # characters; summaries sit at the end
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit"})
KEEPS_MCP_SERVER = frozenset({"compact", "clear"})  # SessionStart sources in the same process


def _session_start(payload: Payload) -> HookOutput:
    session_id = payload["session_id"]
    model = payload.get("model")
    if not isinstance(session_id, str) or not (model is None or isinstance(model, str)):
        msg = "session_id must be a string and model a string if present"
        raise TypeError(msg)
    # This session's hooks stay with this store (0031). Compact and clear keep the running MCP
    # server, so they keep the binding; startup and resume (MCP restarted) bind afresh.
    if payload.get("source") not in KEEPS_MCP_SERVER or bound_store(session_id) is None:
        bind_store(session_id, _current_server())
    backend = backend_for(session_id)
    shown = agent_text.variant()
    version = agent_text.hook_version(shown)  # recorded on the task (MIT-609)
    task_id = hook_client.on_session_start(backend, session_id, model, version)
    # only the agent-driven variants ask the agent to carry the task id (MIT-1022)
    shows_task_id = shown.tools and shown.agent_driven
    context = agent_text.SESSION_START.format(task_id=task_id) if shows_task_id else ""
    start_line = shown.start_line
    if start_line:
        context = f"{context} {start_line.format(store=_session_store(session_id))}"
    if feedback := backend.feedback():  # off unless the store turns it on (decision 0035)
        context = f"{context} {feedback}"
    if (cue := _start_cue(payload)) and (pushed := _inject(backend, session_id, cue)):
        context = f"{context}\n{pushed}"
    context = context.lstrip()  # no task id line: nothing comes before the first text
    try:
        survival.check_daily(send_survival)  # model H, for earlier sessions
    except Exception:
        logger.exception("survival check failed")
    return context_output("SessionStart", context)


def _start_cue(payload: Payload) -> Cue | None:
    """After a compaction, re-inject what it erased; otherwise index the repo's dependencies."""
    if payload.get("source") == "compact":
        return Cue("compaction", "")
    libraries = hook_client.repo_libraries(_text(payload.get("cwd")))
    return (
        Cue("session_index", " ".join(libraries), {"libraries": libraries}) if libraries else None
    )


def _inject(backend: HookBackend, session_id: str, cue: Cue) -> str | None:
    """Return what the push path shows for the cue; None if it is off, finds nothing or fails.

    A path that is off sends nothing anywhere, so its cue (a prompt) never leaves the machine.
    A failure is logged and never costs the hook the rest of its output.
    """
    try:
        if not configured_injection().paths[cue.path].enabled:
            return None
        return backend.inject(session_id, cue)
    except Exception:
        logger.exception("%s injection failed", cue.path)
        return None


def _user_prompt_submit(payload: Payload) -> HookOutput:
    """Mark a task segment (the prompt's hash only); push a confident match, if that is on."""
    session_id, prompt = str(payload["session_id"]), str(payload.get("prompt") or "")
    backend = backend_for(session_id)
    hook_client.on_prompt(backend, session_id, prompt)
    libraries = hook_client.repo_libraries(_text(payload.get("cwd")))
    cue = Cue("prompt", scrub(prompt), {"libraries": libraries} if libraries else None)
    return context_output("UserPromptSubmit", _inject(backend, session_id, cue))


def _pre_tool_use(payload: Payload) -> HookOutput:
    """Push gotchas before an install, a build or an edit to an anchored file (MIT-952).

    Context only: Commons never returns a permission decision, so it never blocks a tool.
    """
    cue = _action_cue(payload)
    if cue is None:
        return None
    session_id = str(payload["session_id"])
    return context_output("PreToolUse", _inject(backend_for(session_id), session_id, cue))


def _action_cue(payload: Payload) -> Cue | None:
    """Return an install or build's command key, or an edited file's repo path, as a cue."""
    tool, tool_input = payload.get("tool_name"), payload.get("tool_input") or {}
    project = _text(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd"))
    cue = None
    if tool == "Bash":
        planned = planned_install(str(tool_input.get("command", "")), project)
        if planned is not None:  # scrubbed whole, then cut, so no secret is cut (MIT-983)
            cue = Cue("install", cut_words(scrub(planned.key), MAX_KEY_LENGTH))
    elif tool in EDIT_TOOLS and (path := _text(tool_input.get("file_path"))):
        cue = Cue("edit", scrub(_repo_path(path, project)))
    libraries = hook_client.repo_libraries(project) if cue else None
    return replace(cue, environment={"libraries": libraries}) if cue and libraries else cue


def _repo_path(path: str, project: str | None) -> str:
    """Return the file relative to the project; outside it only its name: no home path leaves.

    Normalized first, so `<project>/../../Users/x` is outside it, and no `..` part is sent.
    """
    file = PurePosixPath(posixpath.normpath(path))
    if project and file.is_relative_to(root := posixpath.normpath(project)):
        return str(file.relative_to(root))
    return file.name if file.is_absolute() or ".." in file.parts else str(file)


# Claude Code drops a hook's additionalContext past this many characters.
MAX_CONTEXT = 10_000
ContextEvent = Literal[
    "SessionStart", "PreToolUse", "PostToolUse", "PostToolUseFailure", "UserPromptSubmit", "Stop"
]


def context_output(event: ContextEvent, text: str | None) -> HookOutput:
    """Return the hook output that shows `text` to the agent at `event`, or None for no text.

    Additional context, which PreToolUse and PostToolUse place next to the tool's result, and
    Stop gives as a note, never a block (MIT-1022). Cut to MAX_CONTEXT.
    """
    if not text:
        return None
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text[:MAX_CONTEXT]}}


def _post_tool_use(payload: Payload) -> HookOutput:
    return _observe(_tool_use(payload, failed=False), "PostToolUse")


def _post_tool_use_failure(payload: Payload) -> HookOutput:
    return _observe(_tool_use(payload, failed=True), "PostToolUseFailure")


def _observe(use: ToolUse, event: Literal["PostToolUse", "PostToolUseFailure"]) -> HookOutput:
    """Record the call; if a command or its tests failed, push fixes for the error (MIT-951)."""
    backend = backend_for(use.session_id)
    hook_client.on_tool_use(backend, use)
    cue = hook_client.failure_cue(use, failed=event == "PostToolUseFailure")
    return None if cue is None else context_output(event, _inject(backend, use.session_id, cue))


def _session_store(session_id: str) -> str:
    """Name the store this session's hooks use, as `backend_for` picks it, without secrets."""
    bound = bound_store(session_id)
    if bound is None:
        current = _current_server()
        return store_label(None if current is None else current[0])
    return store_label(None if bound["store"] == "local" else bound["store"])


def _current_server() -> tuple[str, str] | None:
    try:
        return hosted_server()
    except NotInitializedError:
        return None


def backend_for(session_id: str) -> HookBackend:
    """Return the store this session was bound to at start (the config, for older ones).

    If the bound server is still the configured one, the configured key is used, so a
    rotated key keeps working.
    """
    current = _current_server()
    bound = bound_store(session_id)
    if bound is None:
        server = current
    elif bound["store"] == "local":
        server = None
    elif current is not None and current[0] == bound["store"]:
        server = current
    else:
        server = (bound["store"], bound.get("key", ""))
    if server is None:
        return LocalBackend(connect)
    return RemoteBackend(remote_client(*server))


def send_survival(session_id: str, retrieval_id: UUID, verdict: SurvivalVerdict) -> None:
    """Send a survival verdict to the store that session's hooks used."""
    backend_for(session_id).survival(session_id, retrieval_id, verdict)


def _tool_use(payload: Payload, *, failed: bool) -> ToolUse:
    """Parse a PostToolUse / PostToolUseFailure payload (shapes checked in decision 0016)."""
    name = str(payload["tool_name"])
    tool_input = payload.get("tool_input") or {}
    is_bash = name == "Bash"
    output, cut = _output(payload, failed=failed)
    return ToolUse(
        session_id=str(payload["session_id"]),
        tool_name=name,
        command=str(tool_input.get("command", "")) if is_bash else None,
        file_path=None if is_bash or failed else _touched_file(name, tool_input),
        new_text=None if is_bash or failed else _new_text(tool_input),
        old_text=None if is_bash or failed else _old_text(tool_input),
        exit_code=_exit_code(payload, failed=failed) if is_bash else None,
        output=output if is_bash else None,
        output_cut=cut,
        doc_lookup=None if failed else doc_lookup(name, tool_input),
        description=_text(tool_input.get("description")) if is_bash else None,
        project_dir=_text(os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd")),
        agent_id=_text(payload.get("agent_id")),
    )


def _touched_file(name: str, tool_input: Payload) -> str | None:
    """Return the file a tool read or changed; a Grep's path only when it is one file."""
    if name == "Grep":
        path = _text(tool_input.get("path"))
        return path if path and Path(path).is_file() else None
    return _text(tool_input.get("file_path") or tool_input.get("notebook_path"))


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _output(payload: Payload, *, failed: bool) -> tuple[str, bool]:
    """Return the end of a Bash call's output, where runners print summaries; and if it was cut.

    A failed call's output is in its `error` text (decision 0016).
    """
    response = payload.get("tool_response") or {}
    if failed:
        text = str(payload.get("error") or "")
    elif isinstance(response, dict):
        text = f"{response.get('stdout') or ''}\n{response.get('stderr') or ''}"
    else:
        text = ""
    return text[-OUTPUT_TAIL:], len(text) > OUTPUT_TAIL


def _old_text(tool_input: Payload) -> str | None:
    """Text an Edit (old_string) or MultiEdit (edits[].old_string) replaced."""
    pieces = [str(edit.get("old_string") or "") for edit in tool_input.get("edits", [])]
    pieces.append(str(tool_input.get("old_string") or ""))
    removed = "\n".join(piece for piece in pieces if piece)
    return removed or None


def _new_text(tool_input: Payload) -> str | None:
    """Text an Edit (new_string), Write (content), or MultiEdit (edits[].new_string) adds."""
    if "edits" in tool_input:
        return "\n".join(str(edit.get("new_string", "")) for edit in tool_input["edits"])
    text = tool_input.get("new_string", tool_input.get("content"))
    return None if text is None else str(text)


def _exit_code(payload: Payload, *, failed: bool) -> int | None:
    """Return the Bash call's exit code; unknown for a background start (MIT-1040).

    `run_in_background` returns as soon as the command starts: its result comes later. A call
    Claude Code timed out failed, as `timeout` would (124).
    """
    if (payload.get("tool_input") or {}).get("run_in_background") is True:
        return None
    if not failed:
        return 0
    if payload.get("is_interrupt"):
        return None
    error = str(payload.get("error", ""))
    return TIMED_OUT if error.startswith("Command timed out") else exit_code_from_error(error)


def _stop(payload: Payload) -> HookOutput:
    transcript = payload.get("transcript_path")
    session_id = str(payload["session_id"])
    cwd = payload.get("cwd")
    backend = backend_for(session_id)
    result = hook_client.on_stop(
        backend,
        session_id,
        str(transcript) if transcript else None,
        cwd if isinstance(cwd, str) else None,
    )
    if result is None or payload.get("stop_hook_active"):  # never stop the agent twice in a row
        return None
    shown = agent_text.variant()
    if not shown.tools:  # every Stop text asks for a commons tool it lacks
        return None
    pointer = _inject(backend, session_id, Cue("stop", ""))  # the store finds what still fails
    text = "\n".join(line for line in (_stop_reason(result, shown), pointer) if line)
    if shown.agent_driven and text:  # the design before MIT-1022 blocked the stop
        return {"decision": "block", "reason": text[:MAX_CONTEXT]}
    return context_output("Stop", text)


def _stop_reason(result: StopResult, shown: agent_text.Variant) -> str | None:
    """Return what to ask before the agent finishes: unreported entries, then a nudge."""
    if shown.agent_driven and result.unreported:
        ids = ", ".join(str(entry_id) for entry_id in result.unreported)
        return agent_text.REPORT_REMINDER.format(task_id=result.task_id, ids=ids)
    if result.nudge:  # the store's per-turn nudge (decision 0034), off unless it turns it on
        return result.nudge
    nudge = shown.nudge  # the eval's per-session variant
    if nudge and result.fixed_failing_tests and not result.searched:
        return nudge.format(task_id=result.task_id)
    return None


HANDLERS: dict[str, Callable[[Payload], HookOutput]] = {
    "session-start": _session_start,
    "pre-tool-use": _pre_tool_use,
    "post-tool-use": _post_tool_use,
    "post-tool-use-failure": _post_tool_use_failure,
    "user-prompt-submit": _user_prompt_submit,
    "stop": _stop,
}


def run_hook(event: str, stdin: TextIO, stdout: TextIO) -> int:
    """Handle one hook event from stdin. Always returns 0; in a capture fork, does nothing."""
    if capture.in_fork():  # the fork must not record, inject or fork again (MIT-947)
        return 0
    _log_to_state_dir()
    try:
        output = HANDLERS[event](_read_payload(stdin))
    except NotInitializedError as error:
        logger.info("%s skipped: %s", event, error)
        return 0
    except Exception:
        logger.exception("%s hook failed", event)
        return 0
    if output is not None:
        stdout.write(json.dumps(output))
    return 0


def _read_payload(stdin: TextIO) -> Payload:
    payload = json.load(stdin)
    if not isinstance(payload, dict):
        msg = "hook payload must be a JSON object"
        raise TypeError(msg)
    return payload


def _log_to_state_dir() -> None:
    for old in list(logger.handlers):
        logger.removeHandler(old)
        old.close()
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(directory / "hooks.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
