"""Capture by fork (MIT-947, decision 2026-12-19-MIT-941-hook-driven-capture).

At Stop, each new recovery (`domain/recoveries.py`) may start a fork: a detached
`commons capture run <recovery id>`, which resumes the session as a copy
(`claude -p --resume <session> --fork-session`) and asks it, with a strict yes/no checklist,
whether the fix belongs in Commons. The copy has the session's whole context and the normal
MCP tools, so its `propose` goes through redaction, risk scanning, duplicates and review
unchanged. Its proposals carry a task id of their own, which is how they are found afterwards.

The launcher sets COMMONS_FORK=1, and every hook exits at once when it is set
(`cli/hooks.run_hook`), so a fork records nothing and never forks again. The instruction goes
in with `-p`, and the copy keeps the session's model, directory and tool list: that is what
lets it read the parent's prompt cache. Edits and commands are denied by permission rules
rather than `--disallowedTools`, which would change the tool list and miss the cache.

Only a local store forks: a hosted server stores recoveries, but the client can't read them.
"""

import json
import os
import subprocess
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from commons.domain.errors import NotFoundError
from commons.domain.recoveries import CaptureConfig, CaptureStatus, CaptureWindow
from commons.service import agent_text
from commons.service.hook_install import commons_executable
from commons.service.identity import configured_capture
from commons.store.connection import Connection
from commons.store.prompt_versions import prompt_version_id
from commons.store.recoveries import capture_window, claim_forks, finish_capture, start_capture

FORK_ENV = "COMMONS_FORK"
FORK_TIMEOUT = 900  # seconds, as an eval session's
# Token counts read from the fork's `usage`, as Claude Code reports them.
USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
# The copy may read and call Commons, never change the user's files or run anything.
DENIED_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit", "Bash")
Connect = Callable[[], AbstractContextManager[Connection]]
Execute = Callable[[dict[str, str], str], str]  # (environment, cwd) -> stdout


def in_fork() -> bool:
    """Whether this process runs inside a capture fork (its hooks must do nothing)."""
    return bool(os.environ.get(FORK_ENV))


def render(window: CaptureWindow, task_id: UUID) -> str:
    """Return the capture prompt for one recovery; its fork proposes under `task_id`."""
    shown = agent_text.variant()
    recorded = [("passing command", window.command)] if window.command else []
    recorded += [("error", error) for error in window.errors]
    lines = "\n".join(
        agent_text.CAPTURE_LINE.format(label=label, text=_one_line(text))
        for label, text in recorded
    )
    return agent_text.CAPTURE_PROMPT.format(
        check=window.check_kind,
        attempts=window.attempts,
        passed_at=window.passed_at.strftime("%Y-%m-%d %H:%M"),
        minutes=round((window.passed_at - window.first_failed_at).total_seconds() / 60),
        recorded=agent_text.CAPTURE_RECORDED.format(lines=lines) if lines else "",
        search=shown.search_name,
        propose=shown.propose_name,
        task_id=task_id,
    )


def _one_line(text: str) -> str:
    """Tool output on one quoted line: no line breaks, clipped."""
    flat = " ".join(text.split())
    limit = agent_text.MAX_CAPTURE_LINE
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


def fork_environment(session_id: str, prompt: str, model: str | None) -> dict[str, str]:
    """Return what `_execute`'s script reads: session, prompt, permissions, model.

    The values travel in the environment and the script quotes them (as `fallback_sources`
    does), so no text, not even the prompt's tool output, becomes a shell word or a flag.
    """
    shown = agent_text.variant()
    allowed = [f"mcp__commons__{name}" for name in (shown.search_name, shown.propose_name)]
    permissions = {"allow": [*allowed, "mcp__commons__report"], "deny": list(DENIED_TOOLS)}
    return {
        FORK_ENV: "1",
        "COMMONS_FORK_SESSION": session_id,
        "COMMONS_FORK_PROMPT": prompt,
        "COMMONS_FORK_SETTINGS": json.dumps({"permissions": permissions}),
        "COMMONS_FORK_MODEL": model or "",
    }


@dataclass(frozen=True)
class ForkResult:
    """What the fork's JSON result says: whether it errored, and what it cost."""

    error: str | None
    cost: dict[str, object]


def fork_result(result: object) -> ForkResult:
    """Read Claude Code's result object (`--output-format json`, or stream-json's last event)."""
    if not isinstance(result, dict):
        return ForkResult("no result object", {})
    usage = result.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    cost: dict[str, object] = {key: _number(usage.get(key), int) for key in USAGE_KEYS}
    cost["cost_usd"] = _number(result.get("total_cost_usd"), float)
    cost["duration_ms"] = _number(result.get("duration_ms"), int)
    cost["num_turns"] = _number(result.get("num_turns"), int)
    failed = result.get("is_error") is not False or result.get("subtype") != "success"
    return ForkResult(
        str(result.get("result") or result.get("subtype"))[:200] if failed else None, cost
    )


def _number(value: object, kind: type[int] | type[float]) -> int | float:
    return kind(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0


def parse_output(stdout: str) -> ForkResult:
    """Read `claude -p --output-format json` output."""
    try:
        return fork_result(json.loads(stdout))
    except json.JSONDecodeError:
        return ForkResult(f"not JSON: {stdout[-200:]}", {})


def run(
    connect: Connect,
    recovery_id: UUID,
    cwd: str,
    *,
    model: str | None = None,
    execute: Execute | None = None,
    capture_task: UUID | None = None,
) -> CaptureStatus:
    """Fork the recovery's session, wait for the copy, and record what it did.

    The copy runs on `model`, else the session's own. It proposes under `capture_task` (a new
    id unless the eval names one to grade by).
    The database is not held while the copy runs (up to FORK_TIMEOUT).
    """
    capture_task = capture_task or uuid4()
    with connect() as conn:
        window = capture_window(conn, recovery_id)
        if window is None:
            msg = f"No recovery {recovery_id}."
            raise NotFoundError(msg)
        start_capture(conn, recovery_id, prompt_version_id(conn, agent_text.capture_version()))
    prompt = render(window, capture_task)
    environment = fork_environment(window.session_id, prompt, model or window.model)
    try:
        result = parse_output((execute or _execute)(environment, cwd))
    except (OSError, subprocess.SubprocessError) as error:
        result = ForkResult(f"{type(error).__name__}: {error}"[:200], {})
    with connect() as conn:
        return finish_capture(
            conn, recovery_id, capture_task, result.cost, failed=result.error is not None
        )


def _execute(environment: dict[str, str], cwd: str) -> str:
    completed = subprocess.run(
        [
            "/usr/bin/env",
            "sh",
            "-c",
            # `--fork-session` gives the copy a new session id; the parent is untouched.
            (
                'exec claude --resume="$COMMONS_FORK_SESSION" --fork-session '
                '--output-format=json --settings="$COMMONS_FORK_SETTINGS" '
                '${COMMONS_FORK_MODEL:+"--model=$COMMONS_FORK_MODEL"} -p "$COMMONS_FORK_PROMPT"'
            ),
        ],
        cwd=cwd,
        env={**os.environ, **environment},
        capture_output=True,
        text=True,
        check=False,
        timeout=FORK_TIMEOUT,
    )
    return completed.stdout


def fork_at_stop(
    connect: Connect, task_id: UUID, cwd: str | None, config: CaptureConfig | None = None
) -> list[UUID]:
    """Start a detached fork for each of the task's new recoveries the day's budget allows."""
    config = config or configured_capture()
    if config.trigger != "fork" or cwd is None or not Path(cwd).is_dir():
        return []
    with connect() as conn, conn.transaction():
        claimed = claim_forks(conn, task_id, config)
    for recovery_id in claimed:
        launch(recovery_id, cwd)
    return claimed


def launch(recovery_id: UUID, cwd: str) -> None:
    """Run `commons capture run <id>` in the background; the hook doesn't wait for it."""
    environment = {
        FORK_ENV: "1",
        "COMMONS_EXECUTABLE": str(commons_executable()),
        "COMMONS_CAPTURE_RECOVERY": str(recovery_id),
    }
    subprocess.Popen(
        [
            "/usr/bin/env",
            "sh",
            "-c",
            'exec "$COMMONS_EXECUTABLE" capture run "$COMMONS_CAPTURE_RECOVERY"',
        ],
        cwd=cwd,
        env={**os.environ, **environment},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
