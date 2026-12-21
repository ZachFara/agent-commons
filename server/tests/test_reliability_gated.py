"""Decision 0034: the gated helpers for reliable propose and report.

All ship switched off except `/commons:record`, which is on by default (owner, 2026-11-08) for
the agent-driven variants: it asks for propose and report, which the shipped agent server no
longer serves (MIT-1023).
"""

import asyncio
import json
import re
import uuid
from pathlib import Path

import psycopg
import pytest
from fastmcp import Client

import factories
from commons.mcp.server import build_server
from commons.service import agent_text
from commons.service.hook_install import commons_hooks
from commons.service.hooks import StopResult, TurnSeen, finish_turn
from commons.service.identity import acting_as
from commons.store.tasks import start_task

PLUGIN = Path(__file__).parents[2] / "client" / "plugin"


def task_with_runs(db: psycopg.Connection, reporter: uuid.UUID, codes: list[int]) -> str:
    session = f"turn-{uuid.uuid4().hex[:8]}"
    task_id = start_task(db, session, reporter, None)
    for code in codes:
        db.execute(
            "INSERT INTO task_events (task_id, kind, data, created_at) "
            "VALUES (%s, 'test_run', %s, clock_timestamp())",
            (task_id, json.dumps({"command": "pytest", "exit_code": code})),
        )
    return session


def test_the_turn_nudge_is_off_by_default(db: psycopg.Connection, reporter: uuid.UUID) -> None:
    session = task_with_runs(db, reporter, [1, 0])
    with acting_as(reporter):
        result = finish_turn(db, session, None, {})
    assert result is not None
    assert result.nudge is None


def test_the_turn_nudge_fires_once_per_qualifying_turn(
    db: psycopg.Connection, reporter: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMMONS_TURN_NUDGE", "on")
    session = task_with_runs(db, reporter, [1, 0])
    with acting_as(reporter):
        first = finish_turn(db, session, None, {})
        second = finish_turn(db, session, None, {})
    assert first is not None
    assert first.nudge == agent_text.TURN_NUDGE.format(task_id=first.task_id)
    assert second is not None
    assert second.nudge is None  # nothing failed and passed in this turn


def test_a_turn_that_searched_or_proposed_is_not_nudged(
    db: psycopg.Connection, reporter: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMMONS_TURN_NUDGE", "on")
    session = task_with_runs(db, reporter, [1, 0])
    row = db.execute("SELECT id FROM tasks WHERE session_id = %s", (session,)).fetchone()
    assert row
    factories.entry(db, reporter, status="pending", task_id=row[0])
    with acting_as(reporter):
        result = finish_turn(db, session, None, {})
    assert result is not None
    assert result.nudge is None


def test_the_commands_setting_also_nudges_when_a_command_failed_and_later_worked(
    db: psycopg.Connection, reporter: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    retried = TurnSeen(fixed_failing_command=True)
    with acting_as(reporter):
        monkeypatch.setenv("COMMONS_TURN_NUDGE", "on")  # the shipped-off test signal ignores it
        assert_nudge(finish_turn(db, task_with_runs(db, reporter, []), None, {}, retried), None)
        monkeypatch.setenv("COMMONS_TURN_NUDGE", "commands")
        session = task_with_runs(db, reporter, [])
        first = finish_turn(db, session, None, {}, retried)
        assert_nudge(first, agent_text.COMMAND_NUDGE)
        assert_nudge(finish_turn(db, session, None, {}), None)  # the next turn retried nothing
        fixed = task_with_runs(db, reporter, [1, 0])  # a fixed test still counts, same text
        assert_nudge(finish_turn(db, fixed, None, {}), agent_text.COMMAND_NUDGE)


def assert_nudge(result: StopResult | None, text: str | None) -> None:
    assert result is not None
    assert result.nudge == (None if text is None else text.format(task_id=result.task_id))


def prompts(monkeypatch: pytest.MonkeyPatch, setting: str | None) -> list[str]:
    if setting:
        monkeypatch.setenv("COMMONS_RECORD_PROMPT", setting)

    async def listed() -> list[str]:
        async with Client(build_server()) as client:
            return [prompt.name for prompt in await client.list_prompts()]

    return asyncio.run(listed())


def test_the_record_prompt_is_offered_unless_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COMMONS_RECORD_PROMPT", raising=False)
    assert prompts(monkeypatch, None) == []  # the shipped server has no propose or report
    monkeypatch.setenv("COMMONS_INSTRUCTIONS_VARIANT", agent_text.AGENT_DRIVEN)
    assert prompts(monkeypatch, None) == ["record"]
    assert prompts(monkeypatch, "off") == []
    assert prompts(monkeypatch, "OFF") == []
    assert prompts(monkeypatch, "on") == ["record"]


def test_the_record_prompt_serves_the_record_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COMMONS_RECORD_PROMPT", raising=False)
    monkeypatch.setenv("COMMONS_INSTRUCTIONS_VARIANT", agent_text.AGENT_DRIVEN)

    async def served() -> list[str]:
        async with Client(build_server()) as client:
            result = await client.get_prompt("record")
            return [getattr(message.content, "text", "") for message in result.messages]

    assert asyncio.run(served()) == [agent_text.RECORD_PROMPT]


def test_the_agent_driven_text_is_the_wider_trigger_and_differs_only_in_the_propose_rule() -> None:
    previous = agent_text.VARIANTS["previous"]
    shipped = agent_text.resolve(agent_text.WIDER_TRIGGER)
    assert shipped == agent_text.VARIANTS[agent_text.AGENT_DRIVEN]
    assert "a bare error page" in shipped.instructions
    assert "a bare error page" not in previous.instructions
    assert (shipped.propose, shipped.search, shipped.start_line) == (
        previous.propose,
        previous.search,
        previous.start_line,
    )


SKILL = PLUGIN / "skills" / "agent-commons" / "SKILL.md"
DESCRIPTION_LIMIT = 300  # short, so it doesn't crowd the skills list (decision 0034)
BODY_LIMIT = 4000


def test_the_skill_stays_inside_its_budgets_and_teaches_without_orders() -> None:
    """Zach's note, section 14: the skill "Teaches how to use Commons" (MIT-1022)."""
    text = SKILL.read_text(encoding="utf-8")
    front, body = text.split("---\n", 2)[1:]
    meta = dict(line.split(": ", 1) for line in front.strip().splitlines())
    assert meta["name"] == "agent-commons"
    assert len(meta["description"]) <= DESCRIPTION_LIMIT
    assert len(body) <= BODY_LIMIT
    # the argument shapes it shows parse, and are only the lookups: commons_get and search
    blocks = [json.loads(b) for b in re.findall(r"```json\n(.*?)```", body, re.DOTALL)]
    assert [sorted(block) for block in blocks] == [
        ["entry_id", "model"],
        ["environment", "model", "query"],
    ]
    for order in ("`propose`", "`report`", "task_id", "Search before", "must", "before finishing"):
        assert order not in text, order


def test_the_plugin_hooks_match_what_join_installs() -> None:
    hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    assert hooks == commons_hooks(Path("commons"))
