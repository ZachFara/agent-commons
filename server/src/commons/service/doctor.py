"""`commons doctor`: check this machine's Agent Commons setup and say what to fix."""

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import httpx2

from commons.domain.duplicates import DuplicateSettings
from commons.domain.errors import (
    InvalidInputError,
    NotInitializedError,
    NotPermittedError,
    StoreUnavailableError,
)
from commons.privacy.redaction import scrub
from commons.service.hook_install import default_settings_path, is_commons_hook
from commons.service.identity import (
    active_store,
    config_path,
    current_reporter,
    hosted_server,
    read_config,
)
from commons.service.local_state import active_sessions, state_dir
from commons.store.connection import Connection
from commons.store.migrate import pending_migrations

Status = Literal["ok", "warn", "fail"]
RECENT = timedelta(hours=24)


@dataclass(frozen=True)
class Check:
    """One line of the report."""

    name: str
    status: Status
    detail: str


Connect = Callable[[], Connection]
Ping = Callable[[str, str], None]


def run_checks(connect: Connect, ping: Ping) -> list[Check]:
    """Run every check; a failure in one doesn't stop the others."""
    checks = [_config(), _store()]
    server = _hosted()
    if server is None:
        checks += _local_database(connect)
    else:
        checks.append(_server(server, ping))
    checks += [_hooks(), _mcp(hosted=server is not None), _hook_log(), _duplicates()]
    checks.append(_sessions(server[0] if server else "local"))
    return checks


def _config() -> Check:
    path = config_path()
    try:
        config = read_config()
    except NotInitializedError:
        return Check("config", "fail", f"none at {path}; run `commons init` or `commons join`")
    mode = "hosted" if "server" in config else "local"
    return Check("config", "ok", f"{path} ({mode} mode)")


def _store() -> Check:
    """Name the store searches, proposals and hooks go to, so a wrong one is plain to see."""
    store = active_store()
    if store is None:
        return Check(
            "store", "warn", "none until `commons init` (local) or `commons join` (hosted)"
        )
    return Check("store", "ok", store)


def _hosted() -> tuple[str, str] | None:
    try:
        return hosted_server()
    except NotInitializedError:
        return None


def _local_database(connect: Connect) -> list[Check]:
    try:
        conn = connect()
    except StoreUnavailableError as error:
        return [Check("database", "fail", str(error))]
    with conn:
        checks = [Check("database", "ok", "reachable")]
        pending = pending_migrations(conn)
        checks.append(
            Check("migrations", "fail", f"{len(pending)} pending; run `commons migrate`")
            if pending
            else Check("migrations", "ok", "up to date")
        )
        try:
            current_reporter(conn)
            checks.append(Check("identity", "ok", "reporter found"))
        except NotInitializedError as error:
            checks.append(Check("identity", "fail", str(error)))
    return checks


def _server(server: tuple[str, str], ping: Ping) -> Check:
    url, key = server
    try:
        ping(url, key)
    except (NotInitializedError, NotPermittedError, httpx2.HTTPError) as error:
        return Check("server", "fail", scrub(f"{url}: {error}"))  # a URL may carry a password
    return Check("server", "ok", scrub(f"{url} accepts your key"))


def _hooks() -> Check:
    path = default_settings_path()
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return Check("hooks", "fail", f"no readable {path}; run `commons install-hooks`")
    ours = [
        (event, str(group.get("matcher", "")))
        for event, groups in settings.get("hooks", {}).items()
        for group in groups
        if any(is_commons_hook(str(hook.get("command", ""))) for hook in group.get("hooks", []))
    ]
    expected = {"SessionStart", "PostToolUse", "PostToolUseFailure", "Stop"}
    missing = expected - {event for event, _ in ours}
    if missing:
        return Check(
            "hooks", "fail", f"missing {', '.join(sorted(missing))}; run `commons install-hooks`"
        )
    stale = []
    if "UserPromptSubmit" not in {event for event, _ in ours}:  # installed before MIT-953
        stale.append("no UserPromptSubmit hook")
    if "PreToolUse" not in {event for event, _ in ours}:  # installed before MIT-952
        stale.append("no PreToolUse hook")
    # Hooks installed before MIT-622 don't see Context7 lookups.
    if not any(event == "PostToolUse" and "query-docs" in m for event, m in ours):
        stale.append("PostToolUse doesn't match Context7's query-docs")
    # Hooks installed before MIT-1026 don't see reads, so full_trace never drops to entry.
    unseen = [
        tool
        for tool in ("Read", "Grep", "NotebookEdit")
        if not any(event == "PostToolUse" and _matches(m, tool) for event, m in ours)
    ]
    if unseen:
        stale.append(f"PostToolUse doesn't match {', '.join(unseen)}")
    if stale:
        return Check("hooks", "warn", f"{'; '.join(stale)}; run `commons install-hooks`")
    return Check("hooks", "ok", f"installed in {path}")


def _matches(matcher: str, tool: str) -> bool:
    """Say whether a Claude Code hook matcher matches `tool`, as Claude Code reads it.

    Empty or `*` is every tool; only letters, digits, `_`, `-`, spaces, `,` and `|` is a list
    of exact names; anything else is an unanchored regex.
    """
    if matcher in {"", "*"}:
        return True
    if re.fullmatch(r"[\w\s,|-]*", matcher):
        return tool in {name.strip() for name in re.split(r"[,|]", matcher)}
    try:
        return re.search(matcher, tool) is not None
    except re.error:
        return False


def _mcp(*, hosted: bool) -> Check:
    path = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"
    try:
        servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})
    except (FileNotFoundError, json.JSONDecodeError):
        servers = {}
    if "commons" in servers:
        return Check("mcp server", "ok", "registered for all projects")
    how = "--transport http" if hosted else "-- uv run ..."
    return Check(
        "mcp server",
        "warn",
        f"not registered at user scope; see INSTALL.md (`claude mcp add {how}`)",
    )


def _hook_log() -> Check:
    path = state_dir() / "hooks.log"
    if not path.exists():
        return Check(
            "hook log", "ok", "no hook has run yet" if not path.parent.exists() else "empty"
        )
    cutoff = datetime.now(UTC) - RECENT
    errors = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stamp, _, rest = line.partition(" ERROR ")
        if rest and _logged_at(stamp) >= cutoff:
            errors += 1
    if errors:
        return Check("hook log", "warn", f"{errors} error(s) in the last day; see {path}")
    return Check("hook log", "ok", "no errors in the last day")


def _logged_at(stamp: str) -> datetime:
    try:
        return datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S").astimezone(UTC)
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)


def _duplicates() -> Check:
    """Show the duplicate settings a server started here would use (decision 0027)."""
    try:
        current = DuplicateSettings.from_environment(os.environ)
    except InvalidInputError as error:
        return Check("duplicates", "fail", str(error))
    return Check("duplicates", "ok", f"{current.action} at similarity {current.threshold}")


def _sessions(store: str) -> Check:
    """Warn about sessions still using another store after a switch (decision 0031)."""
    others = [s for s in active_sessions() if s not in {store, "unknown"}]
    if others:
        return Check(
            "sessions",
            "warn",
            f"{len(others)} session(s) active in the last hour use another store; restart them",
        )
    return Check("sessions", "ok", "every recent session uses this store")
