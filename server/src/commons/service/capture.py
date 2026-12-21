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
through its hook API. The store records which prompt version the fork runs under and sends
only that version's id and the recovery's data; the prompt is rendered here from the text this
client ships, and a version the client doesn't ship is refused (MIT-1037). The client forks
only the session that just stopped. With a hosted store the copy's MCP server is a local proxy
(`commons-mcp --fork-proxy`) to the server's capture endpoint, so what it sends passes
`outgoing` before it leaves the machine.

The launcher sets COMMONS_FORK=1, and every hook exits at once when it is set
(`cli/hooks.run_hook`), so a fork records nothing and never forks again. The instruction goes
in with `-p`, after `--`, and the copy keeps the session's model and directory.

The copy reads a transcript full of untrusted text, so its tools are an allowlist (MIT-995):
no built-in tools, no MCP server but the store's own commons server, no rules or hooks from
the user's settings files, and `dontAsk` refuses every tool but search, propose and report.
That changes the tool list, so the copy no longer reads the parent's prompt cache.

The environment comes from observation, not the agent (MIT-1044): the copy's prompt shows the
OS and the repo's locked library versions this machine observed for the session, and its
`propose` takes those values over what the copy wrote, so it never declines or retries for a
version this machine already knows.
"""

import json
import os
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, get_args
from uuid import UUID, uuid4

from commons.domain.errors import NotFoundError
from commons.domain.lockfiles import named_libraries
from commons.domain.recoveries import CaptureConfig, CaptureStatus, CaptureWindow, CheckKind
from commons.domain.reporters import PrivacyDefault
from commons.privacy.environment import (
    COMMON_TOOLS,
    package_name,
    plain_spec,
    shared_libraries,
)
from commons.privacy.redaction import scrub_json
from commons.service import agent_text
from commons.service.hook_install import commons_executable
from commons.service.identity import current_reporter
from commons.store.connection import Connection
from commons.store.prompt_versions import prompt_version_id
from commons.store.recoveries import capture_window, claim_forks, start_capture
from commons.store.task_events import task_for_session

FORK_ENV = "COMMONS_FORK"
# What this machine observed of the forked session's environment, for the copy's `propose`.
FORK_OBSERVED = "COMMONS_FORK_OBSERVED"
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
        """Record that a fork starts under `capture_task`; return what it starts with.

        None: no such recovery, or it isn't waiting for a fork.
        """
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
    """What a fork starts with: its window, its prompt's version hash, and its tool names.

    `version` names the capture text the store recorded for the fork; `tools` are the search
    and propose names its MCP server serves (the copy may call only those and report). The
    prompt itself is rendered by the client (`render`), never sent by the store.
    """

    window: CaptureWindow
    version: str
    tools: tuple[str, str]


def begin(conn: Connection, recovery_id: UUID, capture_task: UUID | None) -> ForkStart | None:
    """Mark a fork started under this release's capture text, and name it (`begin_capture`)."""
    window = capture_window(conn, recovery_id)
    if window is None:
        return None
    version = agent_text.capture_version()
    if not start_capture(conn, recovery_id, prompt_version_id(conn, version), capture_task):
        return None
    shown = agent_text.variant()
    return ForkStart(window, version.hash, (shown.search_name, shown.propose_name))


@dataclass(frozen=True)
class Observed:
    """The session's environment as this machine observed it, never as an agent stated it.

    `os` is this machine's OS family, `libraries` the repo's locked versions (the hooks' read,
    `hook_client.observed_environment`), `declared` the normalized names the repo depends on.
    """

    os: str | None = None
    libraries: Mapping[str, str] = field(default_factory=dict[str, str])
    declared: frozenset[str] = frozenset()

    def shown(self, recorded: str) -> list[tuple[str, str]]:
        """Return the locked libraries the prompt shows: those `recorded` names, then declared ones.

        Named ones come first, so the cap never cuts the library the error is about.
        """
        named = sorted(named_libraries(dict(self.libraries), recorded).items())
        declared = [
            (name, version)
            for name, version in sorted(self.libraries.items())
            if package_name(name) in self.declared and (name, version) not in named
        ]
        return [*named, *declared][: agent_text.MAX_CAPTURE_LIBRARIES]


def in_fork() -> bool:
    """Whether this process runs inside a capture fork (its hooks must do nothing)."""
    return bool(os.environ.get(FORK_ENV))


def render(start: ForkStart, task_id: UUID, observed: Observed | None = None) -> str | None:
    """Return the capture prompt for one recovery, from the text this client ships; or None.

    The store names a version and sends data, so it can't change the instructions: a version
    this client doesn't ship, a check kind it doesn't know, or tool names no variant serves is
    refused (None). The recorded command and errors, and the `observed` environment, go in
    only as clipped, quoted lines. The fork proposes under `task_id`.
    """
    # shortcut: only this release's text is known; keep released texts here if versions overlap
    version = agent_text.capture_version()
    shown = agent_text.variant()
    window = start.window
    tools = {*agent_text.NAMES, (shown.search_name, shown.propose_name)}
    if (
        start.version != version.hash
        or version.surfaces is None
        or window.check_kind not in get_args(CheckKind)
        or start.tools not in tools
    ):
        return None
    recorded = [("passing command", window.command)] if window.command else []
    recorded += [("error", error) for error in window.errors]
    observed = observed or Observed()
    if observed.os:
        recorded.append((version.surfaces["os_label"], observed.os))
    libraries = observed.shown("\n".join(text for _, text in recorded))
    recorded += [(version.surfaces["library_label"], f"{n} {v}") for n, v in libraries]
    lines = "\n".join(
        version.surfaces["line"].format(label=label, text=_one_line(text))
        for label, text in recorded
    )
    search, propose = start.tools
    return version.surfaces["prompt"].format(
        check=window.check_kind,
        attempts=int(window.attempts),
        passed_at=window.passed_at.strftime("%Y-%m-%d %H:%M"),
        minutes=round((window.passed_at - window.first_failed_at).total_seconds() / 60),
        recorded=version.surfaces["recorded"].format(lines=lines) if lines else "",
        search=search,
        propose=propose,
        task_id=task_id,
        correction=version.surfaces["correction"],
    )


def outgoing(
    arguments: dict[str, object], mode: PrivacyDefault, public: frozenset[str]
) -> dict[str, object] | None:
    """Return a fork's tool call as it may leave for a hosted store, or None if it may not.

    The same rules as everything else the client sends (MIT-1037): local mode sends nothing;
    every string is scrubbed; outside full_trace (and a session the git-blame rule dropped to
    entry is outside it) the environment keeps only public library names, and `tool` follows
    the same rule (`_shared_tool`).
    """
    if mode == "local":
        return None
    scrubbed = scrub_json(arguments)
    environment = scrubbed.get("environment")
    if mode != "full_trace" and isinstance(environment, dict):
        libraries = environment.get("libraries")
        kept = shared_libraries(libraries, public) if isinstance(libraries, dict) else {}
        scrubbed["environment"] = {
            **{k: v for k, v in environment.items() if k not in {"libraries", "tool"}},
            **({"libraries": kept} if kept else {}),
            **_shared_tool(environment.get("tool"), public),
        }
    return scrubbed


def _shared_tool(tool: object, public: frozenset[str]) -> dict[str, str]:
    """Return `tool` as a library would leave: a public or common name, its version only if plain.

    Anything after the name that isn't only a version spec (`plain_spec`: a direct reference,
    a `+local` suffix, a path, arguments, prose) leaves the bare name; any other name drops the
    tool.
    """
    name, _, spec = tool.strip().partition(" ") if isinstance(tool, str) else ("", "", "")
    if not name or not (name.lower() in COMMON_TOOLS or package_name(name) in public):
        return {}
    return {"tool": f"{name} {' '.join(spec.split())}".strip() if plain_spec(spec) else name}


def fork_observed() -> dict[str, Any]:
    """Return what the launcher passed a fork's MCP server as observed; or {}.

    `FORK_OBSERVED` names a file in `run_fork`'s private directory: a big lockfile's versions
    would not fit in an environment variable.
    """
    try:
        found = json.loads(Path(os.environ[FORK_OBSERVED]).read_text(encoding="utf-8"))
    except (KeyError, OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def with_observed(environment: dict[str, Any], observed: Mapping[str, Any]) -> dict[str, Any]:
    """Return a fork's `propose` environment with what this machine observed put in.

    Observed values win over the copy's text: each library it names that the repo locks gets
    the locked version, a `tool` that is a locked library gets its version, and the OS is this
    machine's. No library is added: which ones matter is the copy's call. The checks that
    follow (`validate_proposal`, `outgoing`, `for_sharing`) are unchanged.
    """
    libraries = observed.get("libraries")
    locked = (
        {package_name(str(n)): str(v) for n, v in libraries.items()}
        if isinstance(libraries, dict)
        else {}
    )
    filled = dict(environment)
    named = environment.get("libraries")
    if isinstance(named, dict):
        filled["libraries"] = {n: locked.get(package_name(n), v) for n, v in named.items()}
    tool = environment.get("tool")
    name = tool.split()[0] if isinstance(tool, str) and tool.split() else None
    if name is not None and package_name(name) in locked:
        filled["tool"] = f"{name} {locked[package_name(name)]}"
    if isinstance(observed.get("os"), str):
        filled["os"] = observed["os"]
    return filled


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
    observed: Observed | None = None,
) -> dict[str, str]:
    """Return what `run_fork`'s script reads: session, prompt, permissions, servers, model.

    The values travel in the environment and the script quotes them (as `fallback_sources`
    does), so no text, not even the prompt's tool output, becomes a shell word or a flag.
    `server` is the store's own MCP server (`CaptureStore.fork_server`), so the copy writes
    to the store `run` reads the outcome from; `tools` are its search and propose names. The
    server inherits `observed` (`FORK_OBSERVED`) and fills the copy's `propose` from it.
    """
    observed = observed or Observed()
    permissions = {"allow": [f"mcp__commons__{name}" for name in (*tools, "report")]}
    return {
        FORK_ENV: "1",
        "COMMONS_FORK_SESSION": session_id,
        "COMMONS_FORK_PROMPT": prompt,
        "COMMONS_FORK_SETTINGS": json.dumps({"permissions": permissions}),
        "COMMONS_FORK_MCP": json.dumps({"mcpServers": {"commons": server}}),
        "COMMONS_FORK_MODEL": model or "",
        FORK_OBSERVED: json.dumps({"os": observed.os, "libraries": dict(observed.libraries)}),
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


@dataclass(frozen=True)
class Claimed:
    """A recovery Stop claimed a fork for, and the session that stopped (the one to fork).

    `observed`: that session's environment as this machine saw it (`observed_environment`).
    """

    recovery_id: UUID
    session_id: str
    observed: Observed = field(default_factory=Observed)


def run(
    store: CaptureStore,
    claimed: Claimed,
    cwd: str,
    *,
    config: CaptureConfig | None = None,
    execute: Execute | None = None,
    capture_task: UUID | None = None,
) -> CaptureStatus:
    """Fork the recovery's session, wait for the copy, and record what it did.

    Only `claimed.session_id`, the session that stopped here, is forked: a recovery the store
    places in any other session, or a prompt this client can't render, is recorded `failed`
    and nothing runs (MIT-1037). The copy runs on the model of the session's `config` (its variant
    when randomized), else the session's own. It proposes under `capture_task` (a new id unless
    the eval names one to grade by).
    Nothing of the store is held while the copy runs (up to FORK_TIMEOUT).
    """
    capture_task = capture_task or uuid4()
    recovery_id = claimed.recovery_id
    start = store.begin_capture(recovery_id, capture_task)
    if start is None:
        msg = f"No recovery {recovery_id} waiting for a fork."
        raise NotFoundError(msg)
    window = start.window
    mine = window.session_id == claimed.session_id
    prompt = render(start, capture_task, claimed.observed) if mine else None
    if prompt is None:
        return store.finish_capture(recovery_id, capture_task, {}, failed=True)
    model = (config or CaptureConfig()).for_session(window.session_id).model
    environment = fork_environment(
        window.session_id,
        prompt,
        model or window.model,
        store.fork_server(),
        start.tools,
        claimed.observed,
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
    API key, which would show in the process list as an argument. The observation goes in one
    too: a big lockfile's versions would overflow the environment.
    """
    with tempfile.TemporaryDirectory() as private:  # mkdtemp: mode 0700
        files = {}
        for key, name in (("COMMONS_FORK_MCP", "mcp.json"), (FORK_OBSERVED, "observed.json")):
            files[key] = str(Path(private, name))
            Path(files[key]).write_text(environment[key], encoding="utf-8")
        return _run_claude({**environment, **files}, cwd)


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
                '${COMMONS_FORK_MODEL:+"--model=$COMMONS_FORK_MODEL"} -p -- "$COMMONS_FORK_PROMPT"'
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
        launch(recovery_id, session_id, cwd)
    return claimed


def launch(recovery_id: UUID, session_id: str, cwd: str) -> "subprocess.Popen[bytes]":
    """Run `commons capture run <id> --session <id>` in the background; the hook doesn't wait."""
    environment = {
        FORK_ENV: "1",
        "COMMONS_EXECUTABLE": str(commons_executable()),
        "COMMONS_CAPTURE_RECOVERY": str(recovery_id),
        "COMMONS_CAPTURE_SESSION": session_id,
    }
    return subprocess.Popen(
        [
            "/usr/bin/env",
            "sh",
            "-c",
            (
                'exec "$COMMONS_EXECUTABLE" capture run "$COMMONS_CAPTURE_RECOVERY" '
                '--session="$COMMONS_CAPTURE_SESSION"'
            ),
        ],
        cwd=cwd,
        env={**os.environ, **environment},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
