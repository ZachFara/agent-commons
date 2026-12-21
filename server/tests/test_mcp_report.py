import uuid
from typing import Any

import psycopg
import pytest
from fastmcp import FastMCP
from psycopg.types.json import Jsonb

import factories
from commons.store.outcomes import locked_outcome, save_outcome
from commons.store.reporters import upsert_reporter
from mcp_client import call


@pytest.fixture
def retrieved(server: FastMCP, db: psycopg.Connection, reporter: uuid.UUID) -> tuple[str, str]:
    """Search once so an entry is retrieved; return (task_id, entry_id)."""
    entry_id = factories.entry(db, reporter)
    task_id = str(uuid.uuid4())
    result = call(
        server, "commons_search", {"query": "soft_unicode markupsafe", "task_id": task_id}
    )
    assert str(entry_id) in [hit["entry_id"] for hit in result["data"]]
    return task_id, str(entry_id)


def report(server: FastMCP, task_id: str, entry_id: str, **arguments: object) -> dict[str, Any]:
    return call(
        server,
        "report",
        {
            "task_id": task_id,
            "entry_id": entry_id,
            "agent_assessment": "The fix worked after upgrading Jinja2.",
            **arguments,
        },
    )


def outcome_rows(db: psycopg.Connection, task_id: str) -> list[tuple[Any, ...]]:
    """This task's outcomes; other tests commit outcomes to the shared database."""
    return db.execute(
        "SELECT o.outcome, o.used, o.evidence, o.agent_assessment, r.task_id::text "
        "FROM outcomes o JOIN retrievals r ON r.id = o.retrieval_id WHERE r.task_id = %s",
        (task_id,),
    ).fetchall()


def test_report_creates_an_outcome(
    server: FastMCP, db: psycopg.Connection, retrieved: tuple[str, str]
) -> None:
    task_id, entry_id = retrieved
    result = report(server, task_id, entry_id, outcome="tests_passed", evidence={"cmd": "pytest"})

    assert result["outcome"] == "tests_passed"
    assert result["outcome_source"] == "agent"
    assert outcome_rows(db, retrieved[0]) == [
        (
            "tests_passed",
            None,
            {
                "agent": {"cmd": "pytest"},
                "agent_outcome": "tests_passed",
                "outcome_source": "agent",
            },
            "The fix worked after upgrading Jinja2.",
            task_id,
        )
    ]


def reported_model(db: psycopg.Connection, task_id: str) -> str | None:
    """The model name stored on this task's outcome, read through the view rankings use."""
    row = db.execute(
        "SELECT m.name FROM counted_outcomes o JOIN retrievals r ON r.id = o.retrieval_id "
        "LEFT JOIN models m ON m.id = o.reported_by_model WHERE r.task_id = %s",
        (task_id,),
    ).fetchone()
    assert row is not None
    name: str | None = row[0]
    return name


def test_report_records_the_reporting_model(
    server: FastMCP, db: psycopg.Connection, retrieved: tuple[str, str]
) -> None:
    result = report(server, *retrieved, model="claude-sonnet-5-5")
    assert "error" not in result
    assert reported_model(db, retrieved[0]) == "claude-sonnet-5-5"


def test_report_without_model_records_unknown(
    server: FastMCP, db: psycopg.Connection, retrieved: tuple[str, str]
) -> None:
    report(server, *retrieved)
    assert reported_model(db, retrieved[0]) == "unknown"


def test_a_later_report_without_model_keeps_the_known_one(
    server: FastMCP, db: psycopg.Connection, retrieved: tuple[str, str]
) -> None:
    report(server, *retrieved, model="claude-sonnet-5-5")
    report(server, *retrieved, agent_assessment="Still fine.")
    assert reported_model(db, retrieved[0]) == "claude-sonnet-5-5"


def test_a_later_known_model_replaces_unknown(
    server: FastMCP, db: psycopg.Connection, retrieved: tuple[str, str]
) -> None:
    report(server, *retrieved)
    report(server, *retrieved, model="claude-sonnet-5-5")
    assert reported_model(db, retrieved[0]) == "claude-sonnet-5-5"


def test_hook_writes_keep_the_reported_model(
    server: FastMCP, db: psycopg.Connection, retrieved: tuple[str, str]
) -> None:
    task_id, entry_id = retrieved
    report(server, task_id, entry_id, model="claude-sonnet-5-5")
    row = db.execute(
        "SELECT id FROM retrievals WHERE task_id = %s AND entry_id = %s", (task_id, entry_id)
    ).fetchone()
    assert row is not None
    record = locked_outcome(db, row[0])
    assert record is not None
    save_outcome(db, row[0], record)  # as the Stop hook does, with no model
    assert reported_model(db, task_id) == "claude-sonnet-5-5"


def test_report_without_outcome_records_unknown(
    server: FastMCP, db: psycopg.Connection, retrieved: tuple[str, str]
) -> None:
    result = report(server, *retrieved)
    assert result["outcome"] == "unknown"
    assert result["outcome_source"] is None
    assert [row[0] for row in outcome_rows(db, retrieved[0])] == ["unknown"]


def test_second_report_updates_the_same_outcome(
    server: FastMCP, db: psycopg.Connection, retrieved: tuple[str, str]
) -> None:
    first = report(server, *retrieved, outcome="tests_failed")
    second = report(server, *retrieved, outcome="tests_passed", agent_assessment="Worked on retry.")
    assert first["outcome_id"] == second["outcome_id"]
    assert [(row[0], row[3]) for row in outcome_rows(db, retrieved[0])] == [
        ("tests_passed", "Worked on retry.")
    ]


def test_repeated_searches_in_a_task_get_one_outcome(
    server: FastMCP, db: psycopg.Connection, retrieved: tuple[str, str]
) -> None:
    task_id, entry_id = retrieved
    call(server, "commons_search", {"query": "markupsafe", "task_id": task_id})
    report(server, task_id, entry_id)
    assert len(outcome_rows(db, retrieved[0])) == 1


def test_observed_outcome_wins_over_the_agents(
    server: FastMCP, db: psycopg.Connection, retrieved: tuple[str, str]
) -> None:
    task_id, entry_id = retrieved
    db.execute(
        "INSERT INTO outcomes (retrieval_id, used, outcome, evidence) "
        "SELECT id, 'yes', 'tests_failed', %s FROM retrievals WHERE task_id = %s AND entry_id = %s",
        (Jsonb({"outcome_source": "hook", "observed": {"exit_code": 1}}), task_id, entry_id),
    )
    result = report(server, task_id, entry_id, outcome="tests_passed")

    assert result == {
        "outcome_id": result["outcome_id"],
        "outcome": "tests_failed",
        "outcome_source": "hook",
    }
    ((outcome, used, _evidence, assessment, _task),) = outcome_rows(db, retrieved[0])
    assert (outcome, used, assessment) == (
        "tests_failed",
        "yes",
        "The fix worked after upgrading Jinja2.",
    )


@pytest.mark.parametrize("which", ["other_task", "other_entry", "other_reporter"])
def test_report_on_something_not_retrieved_is_not_found(
    server: FastMCP,
    db: psycopg.Connection,
    retrieved: tuple[str, str],
    which: str,
) -> None:
    task_id, entry_id = retrieved
    if which == "other_task":
        task_id = str(uuid.uuid4())
    elif which == "other_entry":
        entry_id = str(uuid.uuid4())
    else:
        someone_else = upsert_reporter(db, "someone-else", "entry")
        db.execute("UPDATE retrievals SET reporter_id = %s", (someone_else,))
    result = report(server, task_id, entry_id)
    assert result["error"]["code"] == "not_found"
    assert outcome_rows(db, retrieved[0]) == []


def test_empty_assessment_and_bad_outcome_are_invalid(
    server: FastMCP, retrieved: tuple[str, str]
) -> None:
    empty = report(server, *retrieved, agent_assessment=" ")
    assert empty["error"]["code"] == "invalid_input"
    bad = report(server, *retrieved, outcome="worked great")
    assert bad["error"]["code"] == "invalid_input"
    assert "outcome" in bad["error"]["message"]
