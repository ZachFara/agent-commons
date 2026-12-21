"""Layered credit (MIT-1024; design note section 16): A plus B, D settles, H turns a credit.

Nothing that affects credits, rankings or retirement rests on what an agent says.
"""

import uuid

import psycopg
import pytest
from psycopg.types.json import Jsonb

import factories
from commons.domain.outcomes import VerdictResult
from commons.domain.survival import SurvivalVerdict
from commons.service.ranking import rank
from commons.store import decay
from commons.store.outcomes import save_survival
from commons.store.replays import finish_replay, start_replay
from commons.store.reporters import upsert_reporter

LANDED = SurvivalVerdict(landed=True, reverted=False, survived_days=15)
REVERTED = SurvivalVerdict(landed=True, reverted=True, survived_days=2)
NOT_LANDED = SurvivalVerdict(landed=False, reverted=False, survived_days=None)


def retrieval(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    outcome: str = "tests_passed",
    *,
    author: uuid.UUID | None = None,
) -> uuid.UUID:
    """A retrieval by `reporter` of a new entry whose hook-observed outcome the diff check judged.

    The entry is written by `author`, by default someone other than `reporter`.
    """
    author = author or upsert_reporter(db, f"author-{uuid.uuid4().hex[:8]}", "entry")
    outcome_id = factories.outcome(db, factories.entry(db, author), reporter, outcome)
    row = db.execute("SELECT retrieval_id FROM outcomes WHERE id = %s", (outcome_id,)).fetchone()
    assert row
    retrieval_id: uuid.UUID = row[0]
    return retrieval_id


def credited(db: psycopg.Connection, retrieval_id: uuid.UUID) -> tuple[str, str]:
    row = db.execute(
        "SELECT attribution_model::text, result::text FROM credited_verdicts "
        "WHERE retrieval_id = %s",
        (retrieval_id,),
    ).fetchone()
    assert row
    return row[0], row[1]


def event_rule(db: psycopg.Connection, retrieval_id: uuid.UUID, result: str) -> None:
    db.execute(
        "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version, "
        "result, used_for_credit) VALUES (%s, 'event_rule', 'test', %s, true)",
        (retrieval_id, result),
    )


def replay(db: psycopg.Connection, retrieval_id: uuid.UUID, result: VerdictResult | None) -> None:
    """Claim a replay; finish it with `result` unless None (still running)."""
    assert start_replay(db, retrieval_id, ("disputed",))
    if result is not None:
        finish_replay(db, retrieval_id, result, check_passed=None, evidence={}, pair=None)


def score(db: psycopg.Connection, retrieval_id: uuid.UUID) -> float:
    rank(db)
    row = db.execute(
        "SELECT s.score FROM ranking_snapshots s JOIN retrievals r ON r.entry_id = s.entry_id "
        "WHERE r.id = %s ORDER BY s.computed_at DESC LIMIT 1",
        (retrieval_id,),
    ).fetchone()
    assert row
    value: float = row[0]
    return value


def test_an_outcome_only_the_agent_reported_credits_and_ranks_nothing(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    retrieval_id = retrieval(db, reporter)
    db.execute(
        "UPDATE outcomes SET evidence = %s WHERE retrieval_id = %s",
        (Jsonb({"outcome_source": "agent", "agent_outcome": "tests_passed"}), retrieval_id),
    )
    assert credited(db, retrieval_id) == ("diff_check", "unknown")
    assert score(db, retrieval_id) == 0.5  # the prior: no evidence


def test_the_event_rule_decides_unless_the_diff_check_found_none_of_the_fix(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    decided = retrieval(db, reporter)
    event_rule(db, decided, "harmful")
    assert credited(db, decided) == ("event_rule", "harmful")
    assert score(db, decided) == pytest.approx(1 / 3)

    unused = retrieval(db, reporter)
    db.execute("UPDATE outcomes SET used = 'no' WHERE retrieval_id = %s", (unused,))
    event_rule(db, unused, "helpful")
    assert credited(db, unused) == ("diff_check", "ignored")


def test_a_decided_replay_settles_the_retrieval(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    disputed = retrieval(db, reporter)  # B: helpful
    event_rule(db, disputed, "harmful")
    replay(db, disputed, None)
    assert credited(db, disputed) == ("event_rule", "harmful")  # a running replay says nothing

    finish_replay(db, disputed, "helpful", check_passed=True, evidence={}, pair=None)
    assert credited(db, disputed) == ("replay", "helpful")
    assert score(db, disputed) == pytest.approx(2 / 3)

    no_difference = retrieval(db, reporter)
    replay(db, no_difference, "ignored")  # both arms ended alike: no credit either way
    assert credited(db, no_difference) == ("replay", "ignored")
    assert score(db, no_difference) == 0.5


@pytest.mark.parametrize(
    ("outcome", "survival", "expected"),
    [
        ("tests_passed", REVERTED, ("survival", "harmful")),  # downgraded
        ("tests_failed", LANDED, ("survival", "helpful")),  # upgraded
        ("tests_passed", LANDED, ("survival", "helpful")),
        ("tests_passed", NOT_LANDED, ("diff_check", "helpful")),  # undecided: no change
    ],
)
def test_survival_upgrades_or_downgrades_a_credit(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    outcome: str,
    survival: SurvivalVerdict,
    expected: tuple[str, str],
) -> None:
    retrieval_id = retrieval(db, reporter, outcome)
    save_survival(db, retrieval_id, survival)
    assert credited(db, retrieval_id) == expected


def test_survival_never_credits_what_the_layers_below_left_without_a_credit(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    ignored = retrieval(db, reporter)
    db.execute("UPDATE outcomes SET used = 'no' WHERE retrieval_id = %s", (ignored,))
    unknown = retrieval(db, reporter, "unknown")
    settled = retrieval(db, reporter)
    replay(db, settled, "ignored")
    for retrieval_id in (ignored, unknown, settled):
        save_survival(db, retrieval_id, LANDED)
    assert credited(db, ignored) == ("diff_check", "ignored")
    assert credited(db, unknown) == ("diff_check", "unknown")
    assert credited(db, settled) == ("replay", "ignored")


@pytest.mark.parametrize("result", ["helpful", "harmful"])
@pytest.mark.parametrize("survival", [LANDED, REVERTED])
def test_survival_never_overrides_a_decided_replay(
    db: psycopg.Connection, reporter: uuid.UUID, result: VerdictResult, survival: SurvivalVerdict
) -> None:
    # The client posts survival; the server runs the replay, so the replay settles it.
    retrieval_id = retrieval(db, reporter)
    replay(db, retrieval_id, result)
    save_survival(db, retrieval_id, survival)
    assert credited(db, retrieval_id) == ("replay", result)


def test_a_stored_survival_verdict_cannot_be_posted_over(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    retrieval_id = retrieval(db, reporter)
    save_survival(db, retrieval_id, REVERTED)
    save_survival(db, retrieval_id, LANDED)
    assert credited(db, retrieval_id) == ("survival", "harmful")


def test_survival_on_the_authors_own_retrieval_earns_no_credit(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    own = retrieval(db, reporter, "tests_failed", author=reporter)
    save_survival(db, own, LANDED)
    assert credited(db, own) == ("diff_check", "harmful")


def test_retirement_never_reads_an_outcome_only_the_agent_reported(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    observed = retrieval(db, reporter, "tests_failed")
    claimed = retrieval(db, reporter, "tests_failed")
    db.execute(
        'UPDATE outcomes SET evidence = \'{"outcome_source": "agent"}\' WHERE retrieval_id = %s',
        (claimed,),
    )
    entries: dict[uuid.UUID, uuid.UUID] = dict(
        db.execute(
            "SELECT id, entry_id FROM retrievals WHERE id = ANY(%s)", ([observed, claimed],)
        ).fetchall()
    )
    used = decay.used_outcomes(db)
    assert len(used.get(entries[observed], [])) == 1
    assert entries[claimed] not in used
