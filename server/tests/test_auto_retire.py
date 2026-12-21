"""Retire an entry automatically when its credited harmful rate rises (note section 9, MIT-1029).

The rate comes from the layered credited verdicts (MIT-1024), never from what an agent says.
The retirement is an automatic review the dashboard lists, and a human restore undoes it.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
import pytest
from psycopg.types.json import Jsonb
from starlette.testclient import TestClient

import factories
from commons.domain.errors import InvalidInputError
from commons.domain.lifecycle import harmful_enough, retire_harmful_rate
from commons.service.ranking import rank
from commons.store.connection import Connection
from commons.web.app import build_app

ORIGIN = "http://127.0.0.1:8765"


@pytest.fixture
def others(db: psycopg.Connection) -> list[uuid.UUID]:
    """Two reporters who aren't the entries' author (the `reporter` fixture)."""
    ids: list[uuid.UUID] = []
    for _ in range(2):
        row = db.execute(
            "INSERT INTO reporters (pseudonym) VALUES (%s) RETURNING id",
            (f"obs-{uuid.uuid4().hex[:8]}",),
        ).fetchone()
        assert row
        ids.append(row[0])
    return ids


@pytest.fixture
def dashboard(db: psycopg.Connection) -> TestClient:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return TestClient(build_app(test_connection), base_url=ORIGIN, follow_redirects=False)


def approved(db: psycopg.Connection, author: uuid.UUID) -> uuid.UUID:
    """A human-approved entry, with its approval on record."""
    entry_id = factories.entry(
        db, author, symptom=f"harm{uuid.uuid4().hex[:8]} broke the build", human_reviewed=True
    )
    db.execute(
        "INSERT INTO reviews (entry_id, reviewed_by, decision, source, created_at) "
        "VALUES (%s, %s, 'approve', 'human', now() - interval '1 day')",
        (entry_id, author),
    )
    return entry_id


def outcomes(
    db: psycopg.Connection,
    entry_id: uuid.UUID,
    by: list[uuid.UUID],
    results: dict[str, int],
    source: str = "hook",
) -> None:
    """Used outcomes of the entry, taking turns among `by`; the diff check credits hook ones."""
    for index, result in enumerate([r for r, times in results.items() for _ in range(times)]):
        outcome_id = factories.outcome(db, entry_id, by[index % len(by)], result)
        db.execute(
            "UPDATE outcomes SET evidence = %s WHERE id = %s",
            (Jsonb({"outcome_source": source}), outcome_id),
        )


def state(db: psycopg.Connection, entry_id: uuid.UUID) -> tuple[str, bool]:
    row = db.execute(
        "SELECT status::text, human_reviewed FROM entries WHERE id = %s", (entry_id,)
    ).fetchone()
    assert row
    return row[0], row[1]


def auto_retires(db: psycopg.Connection, entry_id: uuid.UUID) -> list[str]:
    rows = db.execute(
        "SELECT reason FROM reviews WHERE entry_id = %s AND decision = 'retire' "
        "AND source = 'auto' ORDER BY created_at",
        (entry_id,),
    )
    return [reason for (reason,) in rows.fetchall()]


@pytest.mark.parametrize(
    ("harmful", "decided", "reporters", "threshold"),
    [
        (3, 6, 2, 0.5),  # half is not above half
        (4, 4, 2, 0.5),  # too few verdicts to mean anything
        (5, 5, 1, 0.5),  # one reporter alone
        (4, 5, 2, 0.8),
    ],
)
def test_not_harmful_enough(harmful: int, decided: int, reporters: int, threshold: float) -> None:
    assert not harmful_enough(harmful, decided, reporters, threshold)


def test_harmful_enough() -> None:
    assert harmful_enough(3, 5, 2, 0.5)
    assert harmful_enough(5, 5, 2, 0.8)


def test_the_threshold_setting() -> None:
    assert retire_harmful_rate(None) == 0.5
    assert retire_harmful_rate("0.7") == 0.7
    for bad in ("1", "-0.1", "half"):
        with pytest.raises(InvalidInputError):
            retire_harmful_rate(bad)


def test_a_mostly_harmful_entry_is_retired_and_the_human_is_told(
    dashboard: TestClient, db: psycopg.Connection, reporter: uuid.UUID, others: list[uuid.UUID]
) -> None:
    entry_id = approved(db, reporter)
    outcomes(db, entry_id, others, {"tests_failed": 4, "tests_passed": 1})

    _count, retired = rank(db)

    assert entry_id in retired
    assert state(db, entry_id) == ("retired", True)  # before the reopen rule sees it
    (reason,) = auto_retires(db, entry_id)
    assert "4 of 5 (80%) from 2 reporters" in reason
    queue = dashboard.get("/queue").text
    assert "Retired automatically" in queue
    assert f"/entries/{entry_id}" in queue.split("Retired automatically", 1)[1]


def test_a_human_restore_undoes_it_and_starts_the_count_over(
    dashboard: TestClient, db: psycopg.Connection, reporter: uuid.UUID, others: list[uuid.UUID]
) -> None:
    entry_id = approved(db, reporter)
    outcomes(db, entry_id, others, {"tests_failed": 5})
    rank(db)
    page = f"{ORIGIN}/entries/{entry_id}"

    restored = dashboard.post(
        f"/entries/{entry_id}/restore",
        data={"reason": "the failures were a broken CI runner"},
        headers={"origin": ORIGIN, "referer": page},
    )
    rank(db)  # the verdicts before the restore no longer count

    assert "corrected=Restored" in restored.headers["location"]
    assert state(db, entry_id) == ("approved", True)
    assert len(auto_retires(db, entry_id)) == 1
    assert f"/entries/{entry_id}" not in dashboard.get("/queue").text


@pytest.mark.parametrize(
    "case", ["balanced", "agent_reported", "one_reporter", "authors_own", "setting"]
)
def test_evidence_that_does_not_retire(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    others: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    entry_id = approved(db, reporter)
    if case == "balanced":
        outcomes(db, entry_id, others, {"tests_failed": 3, "tests_passed": 3})
    elif case == "agent_reported":  # nothing that retires rests on what an agent says
        outcomes(db, entry_id, others, {"tests_failed": 6}, source="agent")
    elif case == "one_reporter":
        outcomes(db, entry_id, others[:1], {"tests_failed": 6})
    elif case == "authors_own":
        outcomes(db, entry_id, [reporter], {"tests_failed": 6})
    else:
        monkeypatch.setenv("COMMONS_RETIRE_HARMFUL_RATE", "0.8")
        outcomes(db, entry_id, others, {"tests_failed": 4, "tests_passed": 1})

    _count, retired = rank(db)

    assert entry_id not in retired
    assert auto_retires(db, entry_id) == []
