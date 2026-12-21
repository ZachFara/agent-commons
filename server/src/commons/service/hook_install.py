"""Merge Agent Commons hooks into Claude Code's settings.json without touching other hooks."""

import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from commons.service.agent_text import CLAUDE_MD_LINE, CLAUDE_MD_MARKERS

# Claude Code reads a matcher with any character beyond letters, digits, _, -, spaces, `,`
# and `|` as an unanchored regex, so this one is anchored: `Edit` must not match NotebookEdit.
# `mcp__.*__query-docs` is Context7's docs tool under any server or plugin name (MIT-622).
# `NotebookEdit`, `Read` and `Grep` let a full_trace session see it touch code git blame gives
# to others (MIT-1026).
POST_TOOL_USE_MATCHER = "^(Bash|Edit|Write|MultiEdit|NotebookEdit|Read|Grep|mcp__.*__query-docs)$"
PRE_TOOL_USE_MATCHER = "^(Bash|Edit|Write|MultiEdit)$"  # installs, builds and edits (MIT-952)

# (Claude Code event, tool matcher or None for all, `commons hook` event, timeout in seconds)
HOOK_EVENTS: tuple[tuple[str, str | None, str, int], ...] = (
    ("SessionStart", None, "session-start", 30),
    ("PreToolUse", PRE_TOOL_USE_MATCHER, "pre-tool-use", 30),
    ("PostToolUse", POST_TOOL_USE_MATCHER, "post-tool-use", 30),
    ("PostToolUseFailure", "Bash", "post-tool-use-failure", 30),
    ("UserPromptSubmit", None, "user-prompt-submit", 30),
    ("Stop", None, "stop", 60),
)
# Matches our hook commands, old (`uv run ... commons hook x`) and new ("/path/commons" hook x).
_OURS = re.compile(r"(?:^|[\s/\"'])commons\"? hook ")


def default_settings_path() -> Path:
    """Return Claude Code's user settings file ($CLAUDE_CONFIG_DIR or ~/.claude)."""
    base = os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
    return Path(base) / "settings.json"


def commons_executable() -> Path:
    """Return the `commons` executable next to this interpreter (clone .venv or uv tool)."""
    return Path(sys.executable).with_name("commons")


def commons_hooks(executable: Path | None = None) -> dict[str, list[Any]]:
    """Return Claude Code hook groups that run `commons hook <event>` with this install."""
    command = f'"{executable or commons_executable()}" hook'
    hooks: dict[str, list[Any]] = {}
    for event, matcher, name, timeout in HOOK_EVENTS:
        group: dict[str, Any] = {
            "hooks": [{"type": "command", "command": f"{command} {name}", "timeout": timeout}]
        }
        if matcher:
            group = {"matcher": matcher, **group}
        hooks[event] = [group]
    return hooks


def is_commons_hook(command: str) -> bool:
    """Return whether a hook command is one of ours, from any version of the installer."""
    return bool(_OURS.search(command))


def merge_hooks(settings: dict[str, Any], ours: dict[str, list[Any]]) -> dict[str, Any]:
    """Return settings with our hook groups replacing any earlier Agent Commons groups.

    Groups belonging to other tools are kept in place. Running it twice changes nothing.
    """
    merged = dict(settings)
    hooks = {event: list(groups) for event, groups in settings.get("hooks", {}).items()}
    for event, groups in hooks.items():
        hooks[event] = [group for group in groups if not _is_ours(group)]
    for event, groups in ours.items():
        hooks.setdefault(event, []).extend(groups)
    merged["hooks"] = {event: groups for event, groups in hooks.items() if groups}
    return merged


def _is_ours(group: dict[str, Any]) -> bool:
    return any(is_commons_hook(str(hook.get("command", ""))) for hook in group.get("hooks", []))


@dataclass(frozen=True)
class InstallResult:
    """Where the hooks went and whether anything changed."""

    settings_path: Path
    changed: bool
    backup_path: Path | None


def install_hooks(settings_path: Path) -> InstallResult:
    """Merge our hooks into the settings file, backing it up first if it changes."""
    current: dict[str, Any] = {}
    if settings_path.exists():
        current = json.loads(settings_path.read_text(encoding="utf-8"))
    merged = merge_hooks(current, commons_hooks())
    if merged == current:
        return InstallResult(settings_path, changed=False, backup_path=None)
    backup = None
    if settings_path.exists():
        backup = settings_path.with_name(settings_path.name + ".agent-commons.bak")
        backup.write_text(settings_path.read_text(encoding="utf-8"), encoding="utf-8")
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return InstallResult(settings_path, changed=True, backup_path=backup)


_START, _END = CLAUDE_MD_MARKERS
_BLOCK = re.compile(rf"{re.escape(_START)}\n.*?{re.escape(_END)}\n?", re.DOTALL)
# The block with the blank line before it that `set_claude_md_block` added to set it apart;
# a newline that only ends the user's previous line is theirs and stays.
_SET_APART = re.compile(rf"(?:(?<=\n)\n)?{_BLOCK.pattern}", re.DOTALL)


def set_claude_md_block(path: Path, *, present: bool) -> bool:
    """Add (or refresh in place) or remove our marked block; return whether the file changed.

    Text outside the markers is kept, so adding and then removing the block restores a file
    that ended in a newline byte for byte. A file left empty by the removal is deleted.
    """
    current = path.read_text(encoding="utf-8") if path.exists() else ""
    block = f"{_START}\n{CLAUDE_MD_LINE}\n{_END}\n"
    if not present:
        updated = _SET_APART.sub("", current, count=1)
    elif _BLOCK.search(current):
        updated = _BLOCK.sub(lambda _: block, current, count=1)
    else:
        separator = "\n" if current.endswith("\n") else "\n\n" if current else ""
        updated = f"{current}{separator}{block}"
    if updated == current:
        return False
    if updated:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(updated, encoding="utf-8")
    else:
        path.unlink()
    return True
