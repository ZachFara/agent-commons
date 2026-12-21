"""Capture by fork (MIT-947, decision 2026-12-19-MIT-941-hook-driven-capture).

At Stop, each new recovery (`domain/recoveries.py`) may start a fork: a detached
`commons capture run <recovery id>`, which resumes the session as a copy
(`claude -p --resume <session> --fork-session`) and asks it, with a strict yes/no checklist,
whether the fix belongs in Commons. The copy has the session's whole context and the capture
MCP server (`commons-mcp --capture`, hosted `/capture/mcp`), the only one that serves `propose`
and `report` (MIT-1023), so its `propose` goes through redaction, risk scanning, duplicates and
review unchanged. Its proposals carry a task id of their own, which is how they are found
afterwards.

The fork is on by default and always runs on the user's machine, where the transcript is
(MIT-1021). The store it talks to is a `CaptureStore`: the local database, or a hosted server
through its hook API, whose capture MCP endpoint then takes the copy's `propose`. The store
renders the prompt and records its version, so a hosted fork is sent the server's text, the
version its rows name, whatever release the client runs.

The launcher sets COMMONS_FORK=1, and every hook exits at once when it is set
(`cli/hooks.run_hook`), so a fork records nothing and never forks again. The instruction goes
in with `-p`, and the copy keeps the session's model and directory.

The copy reads a transcript full of untrusted text, so its tools are an allowlist (MIT-995):
no built-in tools, no MCP server but the store's own commons server, no rules or hooks from
the user's settings files, and `dontAsk` refuses every tool but search, propose and report.
That changes the tool list, so the copy no longer reads the parent's prompt cache.
"""

import json
import os
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4

from commons.domain.errors import NotFoundError
from commons.domain.recoveries import CaptureConfig, CaptureStatus, CaptureWindow
from commons.service import agent_text
from commons.service.hook_install import commons_executable
from commons.service.identity import current_reporter
from commons.store.connection import Connection
from commons.store.prompt_versions import prompt_version_id
from commons.store.recoveries import capture_window, claim_forks, start_capture
from commons.store.task_events import task_for_session

FORK_ENV = "COMMONS_FORK"
# Where a hosted server serves the fork's MCP tools (propose, report); agents use `/mcp`.
CAPTURE_MCP_PATH = "/capture/mcp"
FORK_TIMEOUT = 900  # seconds, as an eval session's
# Token counts read from the fork's `usage`, as Claude Code reports them.
USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
# Deny by default: no built-in tool, only the MCP servers `--mcp-config` names, no settings
# file (their allow rules and hooks), and every tool the fork's settings don't allow refused.
# `run_fork`'s script spells them out (a literal command); the eval's forks pass this tuple.
FORK_FLAGS = ("--tools=", "--strict-mcp-config", "--setting-sources=", "--permission-mode=dontAsk")
Connect = Callable[[], AbstractContextManager[Connection]]
Execute = Callable[[dict[str, str], str], str]  # (environment, cwd) -> stdout


class CaptureStore(Protocol):
    """The store a capture fork works with: the local database or a hosted server."""

    def claim_forks(self, session_id: str, config: CaptureConfig) -> list[UUID]:
        """Mark the session's new recoveries `forked`, as the day's budget allows."""
        ...

    def begin_capture(self, recovery_id: UUID, capture_task: UUID) -> "ForkStart | None":
        """Record that a fork starts on the recovery; return what it starts with (None: no such)."""
        ...

    def finish_capture(
        self, recovery_id: UUID, capture_task: UUID, cost: dict[str, object], *, failed: bool
    ) -> CaptureStatus:
        """Record the fork's outcome from what it proposed under `capture_task`."""
        ...

    def fork_server(self) -> dict[str, object]:
        """Return the MCP server entry the copy proposes through (this store's)."""
        ...


def claim(conn: Connection, session_id: str, config: CaptureConfig) -> list[UUID]:
    """Claim the forks for the current reporter's session (`CaptureStore.claim_forks`)."""
    task_id = task_for_session(conn, session_id, current_reporter(conn))
    if task_id is None:
        return []
    with conn.transaction():
        return claim_forks(conn, task_id, config)


@dataclass(frozen=True)
class ForkStart:
    """What a fork starts with: its window, prompt, and search and propose tool names.

    The store renders the prompt, and `tools` are the names its MCP server serves; the copy may
    call only those and report.
    """

    window: CaptureWindow
    prompt: str
    tools: tuple[str, str]


def begin(conn: Connection, recovery_id: UUID, capture_task: UUID) -> ForkStart | None:
    """Mark a fork started under the prompt rendered here, and its version (`begin_capture`)."""
    window = capture_window(conn, recovery_id)
    if window is None:
        return None
    start_capture(conn, recovery_id, prompt_version_id(conn, agent_text.capture_version()))
    shown = agent_text.variant()
    return ForkStart(window, render(window, capture_task), (shown.search_name, shown.propose_name))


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


def fork_environment(
    session_id: str,
    prompt: str,
    model: str | None,
    server: dict[str, object],
    tools: tuple[str, str],
) -> dict[str, str]:
    """Return what `run_fork`'s script reads: session, prompt, permissions, servers, model.

    The values travel in the environment and the script quotes them (as `fallback_sources`
    does), so no text, not even the prompt's tool output, becomes a shell word or a flag.
    `server` is the store's own MCP server (`CaptureStore.fork_server`), so the copy writes
    to the store `run` reads the outcome from; `tools` are its search and propose names.
    """
    permissions = {"allow": [f"mcp__commons__{name}" for name in (*tools, "report")]}
    return {
        FORK_ENV: "1",
        "COMMONS_FORK_SESSION": session_id,
        "COMMONS_FORK_PROMPT": prompt,
        "COMMONS_FORK_SETTINGS": json.dumps({"permissions": permissions}),
        "COMMONS_FORK_MCP": json.dumps({"mcpServers": {"commons": server}}),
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
    # `usage` is this run's; `total_cost_usd` and `modelUsage` add up the parent's too.
    cost: dict[str, object] = {key: _count(usage.get(key)) for key in USAGE_KEYS}
    cost["duration_ms"] = _count(result.get("duration_ms"))
    cost["num_turns"] = _count(result.get("num_turns"))
    failed = result.get("is_error") is not False or result.get("subtype") != "success"
    return ForkResult(
        str(result.get("result") or result.get("subtype"))[:200] if failed else None, cost
    )


def _count(value: object) -> int:
    return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0


def parse_output(stdout: str) -> ForkResult:
    """Read `claude -p --output-format json` output."""
    try:
        return fork_result(json.loads(stdout))
    except json.JSONDecodeError:
        return ForkResult(f"not JSON: {stdout[-200:]}", {})


def run(
    store: CaptureStore,
    recovery_id: UUID,
    cwd: str,
    *,
    config: CaptureConfig | None = None,
    execute: Execute | None = None,
    capture_task: UUID | None = None,
) -> CaptureStatus:
    """Fork the recovery's session, wait for the copy, and record what it did.

    The copy runs on the model of the session's `config` (its variant when randomized), else
    the session's own. It proposes under `capture_task` (a new id unless the eval names one
    to grade by).
    Nothing of the store is held while the copy runs (up to FORK_TIMEOUT).
    """
    capture_task = capture_task or uuid4()
    start = store.begin_capture(recovery_id, capture_task)
    if start is None:
        msg = f"No recovery {recovery_id}."
        raise NotFoundError(msg)
    window = start.window
    model = (config or CaptureConfig()).for_session(window.session_id).model
    environment = fork_environment(
        window.session_id, start.prompt, model or window.model, store.fork_server(), start.tools
    )
    try:
        result = parse_output((execute or run_fork)(environment, cwd))
    except (OSError, subprocess.SubprocessError) as error:
        result = ForkResult(f"{type(error).__name__}: {error}"[:200], {})
    return store.finish_capture(
        recovery_id, capture_task, result.cost, failed=result.error is not None
    )


def run_fork(environment: dict[str, str], cwd: str) -> str:
    """Run the fork's `claude` with `fork_environment`'s values and FORK_FLAGS; return stdout.

    The MCP config goes in a file only this user can read: a hosted server's entry holds the
    API key, which would show in the process list as an argument.
    """
    with tempfile.TemporaryDirectory() as private:  # mkdtemp: mode 0700
        mcp = Path(private, "mcp.json")
        mcp.write_text(environment["COMMONS_FORK_MCP"], encoding="utf-8")
        return _run_claude({**environment, "COMMONS_FORK_MCP": str(mcp)}, cwd)


def _run_claude(environment: dict[str, str], cwd: str) -> str:
    completed = subprocess.run(
        [
            "/usr/bin/env",
            "sh",
            "-c",
            # `--fork-session` gives the copy a new session id; the parent is untouched.
            (
                'exec claude --resume="$COMMONS_FORK_SESSION" --fork-session --tools= '
                "--strict-mcp-config --setting-sources= --permission-mode=dontAsk "
                '--output-format=json --settings="$COMMONS_FORK_SETTINGS" '
                '--mcp-config="$COMMONS_FORK_MCP" '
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
    store: CaptureStore, session_id: str, cwd: str | None, config: CaptureConfig
) -> list[UUID]:
    """Start a detached fork for each of the session's new recoveries the budget allows."""
    if config.trigger != "fork" or cwd is None or not Path(cwd).is_dir():
        return []
    claimed = store.claim_forks(session_id, config)
    for recovery_id in claimed:
        launch(recovery_id, cwd)
    return claimed


def launch(recovery_id: UUID, cwd: str) -> "subprocess.Popen[bytes]":
    """Run `commons capture run <id>` in the background; the hook doesn't wait for it."""
    environment = {
        FORK_ENV: "1",
        "COMMONS_EXECUTABLE": str(commons_executable()),
        "COMMONS_CAPTURE_RECOVERY": str(recovery_id),
    }
    return subprocess.Popen(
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
