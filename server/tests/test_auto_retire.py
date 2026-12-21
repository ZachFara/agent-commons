"""Retire an entry automatically when its credited harmful rate rises (note section 9, MIT-1029).

The rate comes from the layered credited verdicts (MIT-1024), never from what an agent says.
The retirement is an automatic review the dashboard lists, and a human restore undoes it.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb
from starlette.testclient import TestClient

import factories
from commons.domain.errors import InvalidInputError
from commons.domain.lifecycle import harmful_enough, retire_harmful_rate
from commons.service.ranking import rank
from commons.store.connection import Connection
from commons.store.lifecycle import auto_retired
from commons.store.models import model_id
from commons.store.reporters import upsert_reporter
from commons.web.app import build_app

ORIGIN = "http://127.0.0.1:8765"


def new_reporters(db: psycopg.Connection, count: int, *, vouched: bool) -> list[uuid.UUID]:
    """Reporters who aren't the entries' author; vouched ones are TL2 once rank runs."""
    ids: list[uuid.UUID] = []
    for _ in range(count):
        row = db.execute(
            "INSERT INTO reporters (pseudonym, vouched) VALUES (%s, %s) RETURNING id",
            (f"obs-{uuid.uuid4().hex[:8]}", vouched),
        ).fetchone()
        assert row
        ids.append(row[0])
    return ids


@pytest.fixture
def others(db: psycopg.Connection) -> list[uuid.UUID]:
    """Two trusted reporters who aren't the entries' author (the `reporter` fixture)."""
    return new_reporters(db, 2, vouched=True)


@pytest.fixture
def dashboard(db: psycopg.Connection) -> TestClient:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return TestClient(build_app(test_connection), base_url=ORIGIN, follow_redirects=False)


def live(db: psycopg.Connection, author: uuid.UUID) -> uuid.UUID:
    """An approved entry no human has reviewed."""
    return factories.entry(db, author, symptom=f"harm{uuid.uuid4().hex[:8]} broke the build")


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


def auto_retires(
    db: psycopg.Connection, entry_id: uuid.UUID, decision: str = "retire"
) -> list[str]:
    rows = db.execute(
        "SELECT reason FROM reviews WHERE entry_id = %s AND decision = %s "
        "AND source = 'auto' ORDER BY created_at",
        (entry_id, decision),
    )
    return [reason for (reason,) in rows.fetchall()]


@pytest.mark.parametrize(
    ("harmful", "decided", "reporters", "threshold"),
    [
        (3, 6, 2, 0.5),  # half is not above half
        (4, 4, 2, 0.5),  # too few verdicts to mean anything
        (5, 5, 1, 0.5),  # one reporter alone, in a shared store
        (4, 5, 2, 0.8),
    ],
)
def test_not_harmful_enough(harmful: int, decided: int, reporters: int, threshold: float) -> None:
    assert not harmful_enough(harmful, decided, reporters, threshold, shared=True)


def test_harmful_enough() -> None:
    assert harmful_enough(3, 5, 2, 0.5, shared=True)
    assert harmful_enough(5, 5, 2, 0.8, shared=True)
    assert harmful_enough(5, 5, 1, 0.5, shared=False)  # a store of one reporter
    assert not harmful_enough(4, 4, 1, 0.5, shared=False)


def test_the_threshold_setting() -> None:
    assert retire_harmful_rate(None) == 0.5
    assert retire_harmful_rate("0.7") == 0.7
    for bad in ("1", "-0.1", "half"):
        with pytest.raises(InvalidInputError):
            retire_harmful_rate(bad)


def test_a_mostly_harmful_entry_is_retired_and_the_human_is_told(
    dashboard: TestClient, db: psycopg.Connection, reporter: uuid.UUID, others: list[uuid.UUID]
) -> None:
    entry_id = live(db, reporter)
    outcomes(db, entry_id, others, {"tests_failed": 4, "tests_passed": 1})

    _count, retired, flagged = rank(db)

    assert entry_id in retired
    assert entry_id not in flagged
    assert state(db, entry_id) == ("retired", False)  # before the reopen rule sees it
    (reason,) = auto_retires(db, entry_id)
    assert "harmful rate: credited 4 of 5 (80%) from 2 reporters in 90 days" in reason
    queue = dashboard.get("/queue").text
    assert "Retired automatically" in queue
    assert f"/entries/{entry_id}" in queue.split("Retired automatically", 1)[1]


def test_an_entry_a_human_approved_goes_back_to_the_queue_flagged(
    dashboard: TestClient, db: psycopg.Connection, reporter: uuid.UUID, others: list[uuid.UUID]
) -> None:
    """The rules never override a human approval: the entry leaves retrieval for review."""
    entry_id = approved(db, reporter)
    outcomes(db, entry_id, others, {"tests_failed": 5})

    _count, retired, flagged = rank(db)

    assert entry_id in flagged
    assert entry_id not in retired
    assert state(db, entry_id) == ("pending", False)
    assert auto_retires(db, entry_id) == []
    (reason,) = auto_retires(db, entry_id, "reopen")
    assert reason.startswith("auto-retired: harmful rate: credited 5 of 5 (100%)")
    assert f"/entries/{entry_id}" in dashboard.get("/queue").text.split("Retired automatically")[1]


def test_a_human_restore_undoes_it_and_starts_the_count_over(
    dashboard: TestClient, db: psycopg.Connection, reporter: uuid.UUID, others: list[uuid.UUID]
) -> None:
    entry_id = live(db, reporter)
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
    assert state(db, entry_id) == ("approved", False)
    assert len(auto_retires(db, entry_id)) == 1
    assert entry_id not in [row["id"] for row in auto_retired(db)]  # off the Queue card


@pytest.mark.parametrize(
    "case",
    ["balanced", "agent_reported", "one_reporter", "authors_own", "new_pseudonyms", "setting"],
)
def test_evidence_that_does_not_retire(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    others: list[uuid.UUID],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """A store with more than one reporter takes the strict rules, whatever process runs rank.

    Not inside `serving_hosted()`: an admin's `commons rank` on the shared store is a CLI.
    """
    entry_id = live(db, reporter)
    if case == "balanced":
        outcomes(db, entry_id, others, {"tests_failed": 3, "tests_passed": 3})
    elif case == "agent_reported":  # nothing that retires rests on what an agent says
        outcomes(db, entry_id, others, {"tests_failed": 6}, source="agent")
    elif case == "one_reporter":
        outcomes(db, entry_id, others[:1], {"tests_failed": 6})
    elif case == "authors_own":
        outcomes(db, entry_id, [reporter], {"tests_failed": 6})
    elif case == "new_pseudonyms":  # cheap to make: TL0 reporters' verdicts never retire
        outcomes(db, entry_id, new_reporters(db, 6, vouched=False), {"tests_failed": 6})
    else:
        monkeypatch.setenv("COMMONS_RETIRE_HARMFUL_RATE", "0.8")
        outcomes(db, entry_id, others, {"tests_failed": 4, "tests_passed": 1})

    _count, retired, flagged = rank(db)

    assert entry_id not in retired + flagged
    assert auto_retires(db, entry_id) == []
    assert auto_retires(db, entry_id, "reopen") == []


def test_a_store_of_one_reporter_retires_its_own_harmful_entry(db: psycopg.Connection) -> None:
    """One person's memory: their own hook-observed failures retire, without a trust level."""
    db.execute("TRUNCATE reporters CASCADE")  # rolled back with the test
    me = upsert_reporter(db, f"me-{uuid.uuid4().hex[:8]}", "entry")
    entry_id = live(db, me)
    outcomes(db, entry_id, [me], {"tests_failed": 5, "tests_passed": 1})

    _count, retired, _flagged = rank(db)

    assert entry_id in retired
    (reason,) = auto_retires(db, entry_id)
    assert "credited 5 of 6 (83%) from 1 reporter in 90 days" in reason


def versioned(
    db: psycopg.Connection, entry_id: uuid.UUID, by: list[uuid.UUID], runs: list[tuple[str, str]]
) -> None:
    """Hook-observed used outcomes from askers on (jinja2 version, result), taking turns."""
    for index, (version, result) in enumerate(runs):
        task, when, who = uuid.uuid4(), datetime.now(UTC), by[index % len(by)]
        factories.search(
            db,
            who,
            task,
            privacy_mode="full_trace",
            environment={"libraries": {"Jinja2": version}},
            created_at=when,
        )
        outcome: dict[str, object] = {"used": "yes", "outcome": result}
        factories.retrieval(db, entry_id, who, task, outcome, created_at=when)


def on_jinja2(db: psycopg.Connection, reporter: uuid.UUID) -> uuid.UUID:
    entry_id = live(db, reporter)
    db.execute(
        "UPDATE entries SET environment = %s WHERE id = %s",
        (Jsonb({"language": "python", "libraries": {"jinja2": "2.11"}}), entry_id),
    )
    return entry_id


# (reporters before the cut, reporters harmed after it): each side needs two of its own.
@pytest.mark.parametrize(("before", "harmed"), [(2, 2), (2, 1), (1, 2)])
def test_harm_after_a_library_version_sends_the_entry_back_to_the_queue(
    db: psycopg.Connection, reporter: uuid.UUID, before: int, harmed: int
) -> None:
    """Askers declare their versions, so the version rule flags for a human, never retires."""
    entry_id = on_jinja2(db, reporter)
    observers = new_reporters(db, 4, vouched=True)
    versioned(db, entry_id, observers[:before], [("2.11", "tests_passed")] * 6)
    versioned(db, entry_id, observers[2 : 2 + harmed], [("3.1.2", "tests_failed")] * 5)

    _count, retired, flagged = rank(db)  # 5 of 11 harmful overall: only the version rule

    assert entry_id not in retired
    assert (entry_id in flagged) is (before == harmed == 2)
    if entry_id in flagged:
        assert state(db, entry_id) == ("pending", False)
        (reason,) = auto_retires(db, entry_id, "reopen")
        assert reason.startswith(
            "auto-retired: harmful rate: credited 5 of 5 (100%) from 2 reporters "
            "from jinja2 3.1 on with claude-opus-5-5"
        )


def on_model(
    db: psycopg.Connection,
    entry_id: uuid.UUID,
    by: list[uuid.UUID],
    model: uuid.UUID,
    runs: list[str],
) -> None:
    """Hook-observed used outcomes from askers on `model`, naming no library, taking turns."""
    for index, result in enumerate(runs):
        outcome: dict[str, object] = {"used": "yes", "outcome": result}
        factories.retrieval(
            db, entry_id, by[index % len(by)], uuid.uuid4(), outcome, model_id=model
        )


# (reporters before the cut, reporters harmed after it): each side needs two of its own.
@pytest.mark.parametrize(("before", "harmed"), [(2, 2), (2, 1), (1, 2)])
def test_harm_after_a_model_version_sends_the_entry_back_to_the_queue(
    db: psycopg.Connection, reporter: uuid.UUID, before: int, harmed: int
) -> None:
    tag = uuid.uuid4().hex[:8]
    old, new = (model_id(db, f"test-{tag}-{n}") for n in ("old", "new"))
    # Models are ordered by when each was first seen: both rows are new in this transaction.
    db.execute(
        "UPDATE models SET created_at = now() - CASE id WHEN %s THEN interval '2 days' "
        "ELSE interval '1 day' END WHERE id IN (%s, %s)",
        (old, old, new),
    )
    entry_id = live(db, reporter)
    observers = new_reporters(db, 4, vouched=True)
    on_model(db, entry_id, observers[:before], old, ["tests_passed"] * 6)
    on_model(db, entry_id, observers[2 : 2 + harmed], new, ["tests_failed"] * 5)

    _count, retired, flagged = rank(db)  # 5 of 11 harmful overall: only the version rule

    assert entry_id not in retired
    assert (entry_id in flagged) is (before == harmed == 2)
    if entry_id in flagged:
        assert state(db, entry_id) == ("pending", False)
        (reason,) = auto_retires(db, entry_id, "reopen")
        assert reason.startswith(
            "auto-retired: harmful rate: credited 5 of 5 (100%) from 2 reporters "
            f"from test-{tag}-new on"
        )


def test_the_version_rule_counts_only_verdicts_in_the_window(
    db: psycopg.Connection, reporter: uuid.UUID, others: list[uuid.UUID]
) -> None:
    entry_id = on_jinja2(db, reporter)
    versioned(db, entry_id, others, [("3.1.2", "tests_failed")] * 5)
    db.execute(
        "UPDATE attribution_verdicts SET created_at = now() - interval '100 days' "
        "WHERE retrieval_id IN (SELECT id FROM retrievals WHERE entry_id = %s)",
        (entry_id,),
    )
    versioned(db, entry_id, others, [("2.11", "tests_passed")] * 6)

    _count, retired, flagged = rank(db)

    assert entry_id not in retired + flagged


def test_an_entry_that_has_not_helped_in_a_long_time_is_retired(
    db: psycopg.Connection, reporter: uuid.UUID, others: list[uuid.UUID]
) -> None:
    idle, helped, restored, self_helped, puppet_helped = (
        factories.entry(db, reporter, symptom=f"idle{uuid.uuid4().hex[:8]}") for _ in range(5)
    )
    human = factories.entry(
        db, reporter, symptom=f"idle{uuid.uuid4().hex[:8]}", human_reviewed=True
    )
    db.execute(
        "UPDATE entries SET created_at = now() - interval '200 days' WHERE id = ANY(%s)",
        ([idle, helped, restored, self_helped, puppet_helped, human],),
    )
    outcomes(db, helped, others, {"tests_passed": 1})
    outcomes(db, self_helped, [reporter], {"tests_passed": 1})  # the author's own never counts
    # A TL0 pseudonym is cheap to make: its helpful verdict doesn't reset the clock.
    outcomes(db, puppet_helped, new_reporters(db, 1, vouched=False), {"tests_passed": 1})
    db.execute(
        "INSERT INTO reviews (entry_id, reviewed_by, decision, source) "
        "VALUES (%s, %s, 'restore', 'human')",
        (restored, reporter),
    )

    _count, retired, flagged = rank(db)

    assert {idle, self_helped, puppet_helped} <= set(retired)
    assert helped not in retired + flagged
    assert restored not in retired + flagged
    assert human in flagged  # a human approved it: back to the queue, not retired
    (reason,) = auto_retires(db, idle)
    assert reason.startswith("no credited helpful verdict in 180 days")
    (flag,) = auto_retires(db, human, "reopen")
    assert flag.startswith("auto-retired: no credited helpful verdict in 180 days")
