"""Verdicts per attribution model (decision 2026-12-19-MIT-957-layered-attribution)."""

import shutil
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

import factories
from commons.domain.corrections import Correction
from commons.domain.outcomes import SUCCESS_OUTCOMES, OutcomeKind, OutcomeSample, Report
from commons.ranking.score import score
from commons.service import corrections
from commons.service.identity import acting_as
from commons.service.reports import report
from commons.store.migrate import MIGRATIONS_DIR, apply_migrations
from commons.store.ranking import entry_stats, outcome_samples
from conftest import ADMIN_URL

VERDICTS_MIGRATION = "0036_attribution_verdicts.sql"

# Ranking's queries as they were before verdicts, read straight from outcomes, kept to the
# outcomes a hook observed: since 0063 an outcome only an agent reported credits nothing.
OLD_SAMPLES = """
SELECT r.entry_id, o.outcome = ANY(%(success)s::outcome_kind[]), o.used::text,
       extract(epoch FROM now() - o.created_at) / 86400
FROM counted_outcomes o
JOIN counted_retrievals r ON r.id = o.retrieval_id
JOIN entries e ON e.id = r.entry_id
WHERE e.status = 'approved' AND o.used IN ('yes', 'partial')
  AND o.outcome NOT IN ('unknown', 'abandoned') AND o.evidence->>'outcome_source' = 'hook'
"""
OLD_USED_RATE = """
SELECT e.id,
       (SELECT count(*) FILTER (WHERE o.used IN ('yes', 'partial'))::float
               / nullif(count(*) FILTER (WHERE o.used IS NOT NULL), 0)
        FROM counted_outcomes o JOIN counted_retrievals r ON r.id = o.retrieval_id
        WHERE r.entry_id = e.id)
FROM entries e WHERE e.status = 'approved'
"""
USE = {"yes": 1.0, "partial": 0.5}


def ranking(samples: dict[uuid.UUID, list[OutcomeSample]], used: dict[Any, Any]) -> dict[Any, Any]:
    """What a ranking snapshot holds per entry: score, used rate and success rate."""
    snapshot = {}
    for entry_id, rate in used.items():
        evidence = samples.get(entry_id, [])
        success = sum(s.success for s in evidence) / len(evidence) if evidence else None
        snapshot[entry_id] = (pytest.approx(score(evidence)), rate, success)
    return snapshot


def old_ranking(conn: psycopg.Connection) -> dict[Any, Any]:
    samples: dict[uuid.UUID, list[OutcomeSample]] = {}
    for entry_id, success, used, age in conn.execute(
        OLD_SAMPLES, {"success": list(SUCCESS_OUTCOMES)}
    ):
        sample = OutcomeSample(bool(success), USE[used], float(age))
        samples.setdefault(entry_id, []).append(sample)
    return ranking(samples, dict(conn.execute(OLD_USED_RATE).fetchall()))


def new_ranking(conn: psycopg.Connection) -> dict[Any, Any]:
    return ranking(outcome_samples(conn), {e: rate for e, _, rate in entry_stats(conn)})


@contextmanager
def database_before_verdicts(tmp_path: Path) -> Iterator[psycopg.Connection]:
    """A fresh database migrated up to, not including, the verdicts migration."""
    before = tmp_path / "migrations"
    before.mkdir()
    for path in MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql"):
        if path.name < VERDICTS_MIGRATION:
            shutil.copy(path, before)
    name = f"commons_verdicts_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        with psycopg.connect(make_conninfo(ADMIN_URL, dbname=name)) as conn:
            apply_migrations(conn, before)
            yield conn
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def reporter_row(conn: psycopg.Connection, reliability: float | None) -> uuid.UUID:
    row = conn.execute(
        "INSERT INTO reporters (pseudonym, reliability) VALUES (%s, %s) RETURNING id",
        (f"r-{uuid.uuid4().hex[:8]}", reliability),
    ).fetchone()
    assert row
    reporter_id: uuid.UUID = row[0]
    return reporter_id


Row = tuple[uuid.UUID, uuid.UUID, OutcomeKind, str | None, dict[str, object]]


def outcome_row(conn: psycopg.Connection, row: Row) -> uuid.UUID:
    """(entry, reporter, outcome, used, evidence) as one outcome row."""
    entry_id, reporter, outcome, used, evidence = row
    outcome_id = factories.outcome(conn, entry_id, reporter, outcome)
    conn.execute(
        "UPDATE outcomes SET used = %s, evidence = %s, agent_assessment = %s WHERE id = %s",
        (used, Jsonb(evidence), "it helped" if "agent_outcome" in evidence else None, outcome_id),
    )
    return outcome_id


def fixture_store(conn: psycopg.Connection) -> dict[str, uuid.UUID]:
    """Every kind of outcome ranking treats differently, across a few entries."""
    trusted, unknown = reporter_row(conn, 0.8), reporter_row(conn, None)
    entries = [factories.entry(conn, trusted) for _ in range(4)]
    pending = factories.entry(conn, trusted, status="pending")
    hook: dict[str, object] = {"outcome_source": "hook"}
    agent: dict[str, object] = {"outcome_source": "agent"}
    claim: dict[str, object] = {"outcome_source": "agent", "agent_outcome": "tests_passed"}
    rows: dict[str, Row] = {
        "hook_pass": (entries[0], trusted, "tests_passed", "yes", hook),
        "hook_fail": (entries[0], unknown, "tests_failed", "partial", hook),
        "agent_pass": (entries[0], trusted, "error_resolved", "yes", claim),
        "agent_unknown_rel": (entries[1], unknown, "user_rejected", "partial", agent),
        "not_used": (entries[1], trusted, "tests_passed", "no", hook),
        "used_unknown": (entries[1], trusted, "tests_passed", None, hook),
        "undecided": (entries[2], trusted, "unknown", "yes", claim),
        "abandoned": (entries[2], trusted, "abandoned", "yes", {}),
        "old": (entries[2], trusted, "tests_passed", "yes", hook),
        "excluded_outcome": (entries[3], trusted, "tests_failed", "yes", hook),
        "excluded_retrieval": (entries[3], trusted, "tests_failed", "yes", hook),
        "kept": (entries[3], unknown, "tests_passed", "partial", {}),
        "pending": (pending, trusted, "tests_passed", "yes", hook),
    }
    ids = {name: outcome_row(conn, row) for name, row in rows.items()}
    conn.execute(
        "UPDATE outcomes SET created_at = now() - interval '200 days' WHERE id = %s", (ids["old"],)
    )
    conn.execute("UPDATE outcomes SET excluded = true WHERE id = %s", (ids["excluded_outcome"],))
    conn.execute(
        "UPDATE retrievals SET excluded = true WHERE id = "
        "(SELECT retrieval_id FROM outcomes WHERE id = %s)",
        (ids["excluded_retrieval"],),
    )
    return ids


def verdicts(conn: psycopg.Connection, outcome_id: uuid.UUID) -> dict[str, tuple[Any, ...]]:
    rows = conn.execute(
        "SELECT v.attribution_model::text, v.result::text, v.diff_match, v.check_passed, "
        "v.used_for_credit FROM attribution_verdicts v JOIN outcomes o "
        "ON o.retrieval_id = v.retrieval_id WHERE o.id = %s",
        (outcome_id,),
    )
    return {model: tuple(rest) for model, *rest in rows}


def test_the_backfill_keeps_every_observed_ranking_figure_and_credits_no_agent_outcome(
    tmp_path: Path,
) -> None:
    with database_before_verdicts(tmp_path) as conn:
        ids = fixture_store(conn)
        before = old_ranking(conn)
        assert len(before) >= 4

        assert apply_migrations(conn)[0] == VERDICTS_MIGRATION

        assert new_ranking(conn) == before
        assert verdicts(conn, ids["hook_pass"]) == {"diff_check": ("helpful", 1.0, True, True)}
        assert verdicts(conn, ids["hook_fail"]) == {"diff_check": ("harmful", 0.5, False, True)}
        assert verdicts(conn, ids["agent_pass"]) == {
            "diff_check": ("unknown", 1.0, None, True),
            "self_report": ("helpful", None, True, False),
        }
        assert verdicts(conn, ids["agent_unknown_rel"])["diff_check"][:3] == ("unknown", 0.5, None)
        assert verdicts(conn, ids["not_used"])["diff_check"][0] == "ignored"
        assert verdicts(conn, ids["used_unknown"])["diff_check"] == ("unknown", None, True, True)
        assert verdicts(conn, ids["undecided"]) == {
            "diff_check": ("unknown", 1.0, None, True),
            "self_report": ("helpful", None, True, False),
        }


def test_later_writes_and_corrections_keep_ranking_on_the_outcomes(tmp_path: Path) -> None:
    with database_before_verdicts(tmp_path) as conn:
        apply_migrations(conn)
        ids = fixture_store(conn)
        assert new_ranking(conn) == old_ranking(conn)

        fix = Correction("outcomes", ids["hook_pass"], "used", "no", reason="wrong", by="owner")
        correction_id = corrections.correct(conn, fix)
        corrections.correct(
            conn, Correction("outcomes", ids["kept"], "outcome", "tests_failed", "x", "owner")
        )
        conn.execute("UPDATE outcomes SET used = 'yes' WHERE id = %s", (ids["used_unknown"],))
        assert verdicts(conn, ids["hook_pass"])["diff_check"][:2] == ("ignored", 0.0)
        assert new_ranking(conn) == old_ranking(conn)

        corrections.undo(conn, correction_id, by="owner")
        assert verdicts(conn, ids["hook_pass"])["diff_check"][:2] == ("helpful", 1.0)
        assert new_ranking(conn) == old_ranking(conn)


@pytest.mark.parametrize(
    "kind",
    [
        "tests_passed",
        "error_resolved",
        "user_accepted",
        "tests_failed",
        "error_persisted",
        "user_rejected",
        "abandoned",
        "unknown",
    ],
)
def test_a_check_passes_exactly_for_the_success_outcomes(
    db: psycopg.Connection, reporter: uuid.UUID, kind: OutcomeKind
) -> None:
    outcome_id = factories.outcome(db, factories.entry(db, reporter), reporter, kind)
    expected = None if kind in {"abandoned", "unknown"} else kind in SUCCESS_OUTCOMES
    assert verdicts(db, outcome_id)["diff_check"][2] == expected


def test_a_reported_outcome_adds_an_uncredited_self_report_and_credits_nothing(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    entry_id = factories.entry(db, reporter)
    outcome_id = factories.outcome(db, entry_id, reporter, "unknown")
    db.execute("UPDATE outcomes SET evidence = '{}' WHERE id = %s", (outcome_id,))  # no hook saw it
    row = db.execute("SELECT task_id FROM retrievals WHERE entry_id = %s", (entry_id,)).fetchone()
    assert row
    with acting_as(reporter):
        report(db, Report(row[0], entry_id, "made it worse", "tests_failed", None), None)

    assert db.execute(
        "SELECT outcome::text, evidence->>'outcome_source' FROM outcomes WHERE id = %s",
        (outcome_id,),
    ).fetchone() == ("tests_failed", "agent")
    assert verdicts(db, outcome_id) == {
        "diff_check": ("unknown", 1.0, None, True),  # the agent's word is no check
        "self_report": ("harmful", None, False, False),
    }


def test_excluded_retrievals_take_their_verdicts_out_of_the_counted_view(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    outcome_id = factories.outcome(db, factories.entry(db, reporter), reporter)
    retrieval = db.execute("SELECT retrieval_id FROM outcomes WHERE id = %s", (outcome_id,))
    (retrieval_id,) = retrieval.fetchone() or ()
    counted = "SELECT count(*) FROM counted_attribution_verdicts WHERE retrieval_id = %s"
    assert db.execute(counted, (retrieval_id,)).fetchone() == (1,)

    exclusion = Correction(
        "retrievals", retrieval_id, "excluded", value=True, reason="test traffic", by="owner"
    )
    correction_id = corrections.correct(db, exclusion)
    assert db.execute(counted, (retrieval_id,)).fetchone() == (0,)

    corrections.undo(db, correction_id, by="owner")
    assert db.execute(counted, (retrieval_id,)).fetchone() == (1,)
