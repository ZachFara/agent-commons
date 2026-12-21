"""MIT-1023: agents carry no task id; the server infers the task of a search or a get."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
import pytest
from fastmcp import FastMCP

import factories
from commons.domain.injection import Cue, InjectionConfig
from commons.mcp.server import build_server
from commons.service import injection
from commons.store.connection import Connection
from commons.store.tasks import start_task
from mcp_client import call


@pytest.fixture
def agent(db: psycopg.Connection) -> FastMCP:
    """A working agent's server: `commons_search` and `commons_get` only."""

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return build_server(test_connection)


def word() -> str:
    return f"taskinfer{uuid.uuid4().hex[:8]}"


def searched_tasks(db: psycopg.Connection, reporter: uuid.UUID, query: str) -> list[uuid.UUID]:
    rows = db.execute(
        "SELECT task_id FROM searches WHERE reporter_id = %s AND query = %s", (reporter, query)
    ).fetchall()
    return [row[0] for row in rows]


def test_a_search_without_a_task_id_joins_the_callers_session_task(
    agent: FastMCP, db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    task_id = start_task(db, f"session-{uuid.uuid4()}", reporter, None)
    query = word()
    entry_id = factories.entry(db, reporter, symptom=f"{query} broke the build")

    result = call(agent, "commons_search", {"query": query})

    assert [hit["entry_id"] for hit in result["data"]] == [str(entry_id)]
    assert searched_tasks(db, reporter, query) == [task_id]
    row = db.execute(
        "SELECT task_id FROM retrievals WHERE entry_id = %s AND path = 'search'", (entry_id,)
    ).fetchone()
    assert row == (task_id,)


def test_a_search_with_no_task_to_join_is_still_logged(
    agent: FastMCP, db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    query = word()
    call(agent, "commons_search", {"query": query})
    [task_id] = searched_tasks(db, reporter, query)
    assert db.execute("SELECT 1 FROM tasks WHERE id = %s", (task_id,)).fetchone() is None


def test_a_task_id_given_still_wins(
    agent: FastMCP, db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    start_task(db, f"session-{uuid.uuid4()}", reporter, None)
    given, query = uuid.uuid4(), word()
    call(agent, "commons_search", {"query": query, "task_id": str(given)})
    assert searched_tasks(db, reporter, query) == [given]


def test_a_get_without_a_task_id_joins_the_task_of_the_push_that_named_it(
    agent: FastMCP, db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    query = word()
    entry_id = factories.entry(db, reporter, symptom=f"{query} broke the build")
    pushed_in = uuid.uuid4()
    pushed = injection.decide_injection(
        db, pushed_in, Cue("failure", query), InjectionConfig(holdout_rate=0.0)
    )
    assert pushed is not None
    start_task(db, f"session-{uuid.uuid4()}", reporter, None)  # a newer session's task loses

    result = call(agent, "commons_get", {"entry_id": str(entry_id)})

    assert result["data"][0]["entry_id"] == str(entry_id)
    rows: dict[str, uuid.UUID] = dict(
        db.execute(
            "SELECT path, CASE WHEN path = 'mcp_get' THEN pointed_by ELSE id END "
            "FROM retrievals WHERE task_id = %s",
            (pushed_in,),
        ).fetchall()
    )
    assert rows["mcp_get"] == rows["failure"]
