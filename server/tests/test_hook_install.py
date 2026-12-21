import json
import re
from pathlib import Path
from typing import Any

import pytest

from commons.cli.main import main
from commons.service.hook_install import (
    POST_TOOL_USE_MATCHER,
    PRE_TOOL_USE_MATCHER,
    commons_executable,
    commons_hooks,
    is_commons_hook,
    merge_hooks,
)

OTHER_TOOL = {"matcher": "Bash", "hooks": [{"type": "command", "command": "lint-on-save"}]}
STALE_OURS = {
    "hooks": [{"type": "command", "command": "uv run --directory /old/server commons hook stop"}]
}


def test_hooks_run_this_installs_commons_executable() -> None:
    hooks = commons_hooks()
    command = hooks["SessionStart"][0]["hooks"][0]["command"]
    assert command == f'"{commons_executable()}" hook session-start'
    assert commons_executable().exists()
    assert set(hooks) == {
        "SessionStart",
        "PreToolUse",
        "PostToolUse",
        "PostToolUseFailure",
        "UserPromptSubmit",
        "Stop",
    }
    assert hooks["PostToolUse"][0]["matcher"] == POST_TOOL_USE_MATCHER


@pytest.mark.parametrize(
    ("tool", "matched"),
    [
        ("Bash", True),
        ("Edit", True),
        ("Write", True),
        ("MultiEdit", True),
        ("mcp__context7__query-docs", True),
        ("mcp__claude_ai_Context7__query-docs", True),
        ("mcp__plugin_context7_context7__query-docs", True),
        ("mcp__claude_ai_Context7__resolve-library-id", False),
        ("NotebookEdit", True),
        ("TodoWrite", False),
        ("Read", True),
        ("Grep", True),
        ("Glob", False),
    ],
)
def test_the_post_tool_use_matcher_covers_query_docs(tool: str, *, matched: bool) -> None:
    """Claude Code tests a regex matcher with RegExp.test, unanchored, so ours is anchored."""
    assert bool(re.search(POST_TOOL_USE_MATCHER, tool)) is matched


@pytest.mark.parametrize(
    ("tool", "matched"),
    [
        ("Bash", True),
        ("Edit", True),
        ("Write", True),
        ("MultiEdit", True),
        ("NotebookEdit", False),
        ("TodoWrite", False),
        ("mcp__context7__query-docs", False),
    ],
)
def test_the_pre_tool_use_matcher_covers_commands_and_edits_only(
    tool: str, *, matched: bool
) -> None:
    assert bool(re.search(PRE_TOOL_USE_MATCHER, tool)) is matched


@pytest.mark.parametrize(
    ("command", "ours"),
    [
        ("uv run --directory /x/server commons hook stop", True),
        ('"/home/a b/.local/bin/commons" hook stop', True),
        ("/opt/venv/bin/commons hook post-tool-use", True),
        ("commons hook session-start", True),
        ("lint-on-save", False),
        ("mycommons hook stop", False),
    ],
)
def test_recognizes_commons_hooks_from_any_installer_version(command: str, *, ours: bool) -> None:
    assert is_commons_hook(command) is ours


def test_merge_keeps_other_tools_and_replaces_stale_commons_hooks() -> None:
    settings: dict[str, Any] = {
        "model": "opus",
        "hooks": {"PostToolUse": [OTHER_TOOL], "Stop": [STALE_OURS]},
    }
    merged = merge_hooks(settings, commons_hooks())
    assert merged["model"] == "opus"
    assert merged["hooks"]["PostToolUse"][0] == OTHER_TOOL
    assert merged["hooks"]["Stop"] == commons_hooks()["Stop"]
    assert merged["hooks"]["SessionStart"] == commons_hooks()["SessionStart"]
    assert merge_hooks(merged, commons_hooks()) == merged


def test_merge_replaces_an_old_matcher_post_tool_use_group() -> None:
    """An install from before MIT-622 has a PostToolUse group that can't see query-docs."""
    old = {
        "matcher": "Bash|Edit|Write|MultiEdit",
        "hooks": [{"type": "command", "command": '"/old/bin/commons" hook post-tool-use'}],
    }
    settings: dict[str, Any] = {"hooks": {"PostToolUse": [OTHER_TOOL, old]}}
    merged = merge_hooks(settings, commons_hooks())
    assert merged["hooks"]["PostToolUse"] == [OTHER_TOOL, *commons_hooks()["PostToolUse"]]
    assert merged["hooks"]["PostToolUse"][1]["matcher"] == POST_TOOL_USE_MATCHER


def test_install_hooks_command_writes_backs_up_and_is_idempotent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = tmp_path / "settings.json"
    original = {"theme": "dark", "hooks": {"PostToolUse": [OTHER_TOOL]}}
    settings.write_text(json.dumps(original), encoding="utf-8")

    assert main(["install-hooks", "--settings", str(settings)]) == 0
    written = json.loads(settings.read_text(encoding="utf-8"))
    assert written["theme"] == "dark"
    assert written["hooks"]["PostToolUse"][0] == OTHER_TOOL
    assert len(written["hooks"]["PostToolUse"]) == 2
    assert written["hooks"]["PostToolUse"][1]["matcher"] == POST_TOOL_USE_MATCHER
    assert "SessionStart" in written["hooks"]
    backup = tmp_path / "settings.json.agent-commons.bak"
    assert json.loads(backup.read_text(encoding="utf-8")) == original

    assert main(["install-hooks", "--settings", str(settings)]) == 0
    assert capsys.readouterr().out.endswith(f"hooks already installed in {settings}\n")


def test_install_hooks_creates_missing_settings(tmp_path: Path) -> None:
    settings = tmp_path / "new" / "settings.json"
    assert main(["install-hooks", "--settings", str(settings)]) == 0
    assert set(json.loads(settings.read_text(encoding="utf-8"))) == {"hooks"}
