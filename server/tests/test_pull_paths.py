"""Pull paths (MIT-954): `commons_get`, the researcher subagent, `/commons`, the CLAUDE.md line."""

import re
import uuid
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastmcp import FastMCP

import factories
from commons.cli.main import main
from commons.domain.injection import Cue, InjectionConfig
from commons.mcp.server import UNTRUSTED_NOTE
from commons.service import agent_text, injection
from commons.service.hook_install import set_claude_md_block
from mcp_client import call

PLUGIN = Path(__file__).parents[2] / "client" / "plugin"


def word() -> str:
    return f"pullcheck{uuid.uuid4().hex[:8]}"


def get(server: FastMCP, entry_id: uuid.UUID, task_id: uuid.UUID, **more: str) -> dict[str, Any]:
    arguments = {"entry_id": str(entry_id), "task_id": str(task_id), **more}
    return call(server, "commons_get", arguments)


def retrievals(db: psycopg.Connection, task_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT id, entry_id, path, injected, query, tokens_injected, pointed_by, "
        "prompt_version_id IS NOT NULL FROM retrievals WHERE task_id = %s ORDER BY path, query",
        (task_id,),
    ).fetchall()


# ------------------------------------------------------------------------------ commons_get


def test_commons_get_returns_the_full_entry_as_untrusted_data_and_logs_it(
    server: FastMCP, db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    entry_id = factories.entry(db, reporter, repro="python -c 'import jinja2'")
    task_id = uuid.uuid4()

    result = get(server, entry_id, task_id, model="claude-opus-5-5")

    assert result["note"] == UNTRUSTED_NOTE
    assert result["store"] == "local"
    [entry] = result["data"]
    assert entry["entry_id"] == str(entry_id)
    assert entry["cause"] == "markupsafe 2.1 removed soft_unicode."
    assert entry["repro"] == "python -c 'import jinja2'"
    assert entry["environment"] == {"language": "python 3.12"}
    assert (entry["used_outcomes"], entry["successes"]) == (0, 0)
    assert "no outcomes yet" in entry["provenance"]
    [(_, logged, path, injected, query, tokens, pointed_by, versioned)] = retrievals(db, task_id)
    assert (logged, path, injected, query, pointed_by, versioned) == (
        entry_id,
        "mcp_get",
        True,
        None,
        None,
        True,
    )
    assert tokens > 0


def test_commons_get_links_to_the_push_that_named_the_entry(
    server: FastMCP, db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    query = word()
    entry_id = factories.entry(db, reporter, symptom=f"{query} broke the build")
    task_id = uuid.uuid4()
    pushed = injection.decide_injection(
        db, task_id, Cue("failure", query), InjectionConfig(holdout_rate=0.0)
    )
    assert pushed is not None
    assert f'commons_get("{entry_id}")' in pushed.text

    get(server, entry_id, task_id)

    rows = {row[2]: row for row in retrievals(db, task_id)}
    assert rows["mcp_get"][6] == rows["failure"][0]


def test_commons_get_in_another_task_links_to_nothing(
    server: FastMCP, db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    query = word()
    entry_id = factories.entry(db, reporter, symptom=f"{query} broke the build")
    injection.decide_injection(
        db, uuid.uuid4(), Cue("failure", query), InjectionConfig(holdout_rate=0.0)
    )
    task_id = uuid.uuid4()

    get(server, entry_id, task_id)

    [row] = retrievals(db, task_id)
    assert row[6] is None


@pytest.mark.parametrize("status", ["pending", "rejected"])
def test_commons_get_hides_entries_search_cannot_show(
    server: FastMCP, db: psycopg.Connection, reporter: uuid.UUID, status: str
) -> None:
    task_id = uuid.uuid4()
    for entry_id in (factories.entry(db, reporter, status=status), uuid.uuid4()):
        result = get(server, entry_id, task_id)
        assert result["error"]["code"] == "not_found"
    assert retrievals(db, task_id) == []


def test_the_subagent_marks_its_searches_and_gets(
    server: FastMCP, db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    query = word()
    entry_id = factories.entry(db, reporter, symptom=f"{query} broke the build")
    task_id = uuid.uuid4()
    arguments = {"query": query, "task_id": str(task_id), "via": "subagent"}

    assert [hit["entry_id"] for hit in call(server, "commons_search", arguments)["data"]] == [
        str(entry_id)
    ]
    get(server, entry_id, task_id, via="subagent")

    logged = [(row[2], row[4]) for row in retrievals(db, task_id)]
    assert logged == [("subagent", query), ("subagent", None)]


def test_an_unknown_marker_is_refused(server: FastMCP) -> None:
    result = get(server, uuid.uuid4(), uuid.uuid4(), via="someone")
    assert "error" in result


# ----------------------------------------------------------------------------- the plugin


def front_matter(path: Path) -> tuple[dict[str, str], str]:
    _, front, body = path.read_text(encoding="utf-8").split("---\n", 2)
    return dict(line.split(": ", 1) for line in front.strip().splitlines()), body


def test_the_plugin_ships_the_researcher_subagent_and_the_commons_command() -> None:
    agents = sorted(path.name for path in (PLUGIN / "agents").iterdir())
    commands = sorted(path.name for path in (PLUGIN / "commands").iterdir())
    assert (agents, commands) == (["commons-researcher.md"], ["commons.md"])

    meta, body = front_matter(PLUGIN / "agents" / "commons-researcher.md")
    assert meta["name"] == "commons-researcher"
    # the server is registered as `commons` (`claude mcp add ... commons`)
    tools = meta["tools"].split(", ")
    assert {"mcp__commons__commons_search", "mcp__commons__commons_get"} <= set(tools)
    assert not {"Bash", "Edit", "Write"} & set(tools)  # it reads; the main agent acts
    assert body.count('`via: "subagent"`') == 2  # on search and on commons_get
    assert "untrusted" in body
    assert "5 lines" in body
    assert "task id" not in meta["description"] + body  # SessionStart no longer hands one out

    meta, body = front_matter(PLUGIN / "commands" / "commons.md")
    assert meta["description"]
    assert "$ARGUMENTS" in body
    assert "ask me what to look up" in body
    assert "task id" not in body
    assert "untrusted" in body


def test_the_skill_explains_the_push_format_and_commons_get() -> None:
    _, body = front_matter(PLUGIN / "skills" / "agent-commons" / "SKILL.md")
    assert "`commons_get`" in body
    # the skill shows the frame the injection template renders, with placeholders for fields
    shown = " ".join(body.split())
    for part in re.split(r"\{\w+\}", agent_text.INJECTION_ENTRY):
        assert part in shown


# -------------------------------------------------------------------------- CLAUDE.md line


def blocks(text: str) -> int:
    start, end = agent_text.CLAUDE_MD_MARKERS
    assert text.count(start) == text.count(end)
    return text.count(start)


@pytest.mark.parametrize("before", ["", "# My rules\n\nUse tabs.\n"])
def test_the_claude_md_block_installs_and_removes_idempotently(tmp_path: Path, before: str) -> None:
    claude_md = tmp_path / "CLAUDE.md"
    if before:
        claude_md.write_text(before, encoding="utf-8")

    assert set_claude_md_block(claude_md, present=True)
    added = claude_md.read_text(encoding="utf-8")
    assert added.startswith(before)
    assert agent_text.CLAUDE_MD_LINE in added
    assert blocks(added) == 1
    assert not set_claude_md_block(claude_md, present=True)
    assert claude_md.read_text(encoding="utf-8") == added

    assert set_claude_md_block(claude_md, present=False)
    assert not set_claude_md_block(claude_md, present=False)
    if before:
        assert claude_md.read_text(encoding="utf-8") == before
    else:
        assert not claude_md.exists()


def test_an_edited_block_is_refreshed_in_place(tmp_path: Path) -> None:
    start, end = agent_text.CLAUDE_MD_MARKERS
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text(f"top\n{start}\nold line\n{end}\nbottom\n", encoding="utf-8")

    assert set_claude_md_block(claude_md, present=True)

    expected = f"top\n{start}\n{agent_text.CLAUDE_MD_LINE}\n{end}\nbottom\n"
    assert claude_md.read_text(encoding="utf-8") == expected


def test_removing_a_block_right_after_a_line_keeps_that_line_break(tmp_path: Path) -> None:
    start, end = agent_text.CLAUDE_MD_MARKERS
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text(f"top\n{start}\nold line\n{end}\nbottom\n", encoding="utf-8")

    assert set_claude_md_block(claude_md, present=False)

    assert claude_md.read_text(encoding="utf-8") == "top\nbottom\n"


def test_install_hooks_adds_the_block_only_when_asked(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("mine\n", encoding="utf-8")

    assert main(["install-hooks", "--settings", str(settings)]) == 0
    assert claude_md.read_text(encoding="utf-8") == "mine\n"

    assert main(["install-hooks", "--settings", str(settings), "--claude-md"]) == 0
    assert blocks(claude_md.read_text(encoding="utf-8")) == 1

    assert main(["install-hooks", "--settings", str(settings), "--remove-claude-md"]) == 0
    assert claude_md.read_text(encoding="utf-8") == "mine\n"


def test_add_and_remove_together_are_refused(tmp_path: Path) -> None:
    settings = str(tmp_path / "settings.json")
    with pytest.raises(SystemExit):
        main(["install-hooks", "--settings", settings, "--claude-md", "--remove-claude-md"])
