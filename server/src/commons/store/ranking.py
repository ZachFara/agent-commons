from collections import defaultdict
from datetime import datetime
from uuid import UUID

from commons.domain.outcomes import (
    DECISIVE_RESULTS,
    AttributionModel,
    OutcomeKind,
    OutcomeSample,
)
from commons.store.connection import Connection

# Credited verdicts that say whether the entry worked (decision
# 2026-12-19-MIT-957-layered-attribution): the entry was used and the check was decisive.
# Only the diff check's: the score moves to the event rule in its own change (MIT-959).
_SAMPLES = """
SELECT r.entry_id, v.result = 'helpful', v.diff_match,
       v.evidence->>'outcome_source' = 'hook', rp.reliability,
       extract(epoch FROM now() - v.created_at) / 86400
FROM counted_attribution_verdicts v
JOIN counted_retrievals r ON r.id = v.retrieval_id
JOIN reporters rp ON rp.id = r.reporter_id
JOIN entries e ON e.id = r.entry_id
WHERE e.status = 'approved' AND e.deleted_at IS NULL AND v.used_for_credit
  AND v.attribution_model = %(use)s AND v.result = ANY(%(decisive)s::verdict_result[])
"""

# The used rate is the share of known diff checks that found the fix in the work.
_ENTRY_STATS = """
SELECT e.id,
       (SELECT count(*) FROM counted_retrievals r
        WHERE r.entry_id = e.id AND r.created_at > now() - interval '30 days'),
       (SELECT count(*) FILTER (WHERE v.diff_match > 0)::float / nullif(count(v.diff_match), 0)
        FROM counted_attribution_verdicts v JOIN counted_retrievals r ON r.id = v.retrieval_id
        WHERE r.entry_id = e.id AND v.used_for_credit AND v.attribution_model = %(use)s)
FROM entries e WHERE e.status = 'approved' AND e.deleted_at IS NULL
"""

USE_MODEL: AttributionModel = "diff_check"


def outcome_samples(conn: Connection) -> dict[UUID, list[OutcomeSample]]:
    """Scoring evidence per approved entry."""
    samples: dict[UUID, list[OutcomeSample]] = defaultdict(list)
    rows = conn.execute(_SAMPLES, {"decisive": list(DECISIVE_RESULTS), "use": USE_MODEL}).fetchall()
    for entry_id, success, use, observed, reliability, age_days in rows:
        samples[entry_id].append(
            OutcomeSample(
                success=bool(success),
                use=use,
                observed=bool(observed),
                reporter_reliability=reliability,
                age_days=float(age_days),
            )
        )
    return samples


def entry_stats(conn: Connection) -> list[tuple[UUID, int, float | None]]:
    """(entry id, retrievals in 30 days, used rate) for every approved entry."""
    return [
        (entry, count, rate)
        for entry, count, rate in conn.execute(_ENTRY_STATS, {"use": USE_MODEL}).fetchall()
    ]


def write_snapshot(
    conn: Connection,
    entry_id: UUID,
    computed_at: datetime,
    stats: tuple[float, int, float | None, float | None],
) -> None:
    """Insert one ranking snapshot: (score, retrieval_count_30d, used_rate, success_rate)."""
    score, retrievals_30d, used_rate, success_rate = stats
    conn.execute(
        "INSERT INTO ranking_snapshots (entry_id, computed_at, score, retrieval_count_30d, "
        "used_rate, success_rate) VALUES (%s, %s, %s, %s, %s, %s)",
        (entry_id, computed_at, score, retrievals_30d, used_rate, success_rate),
    )


def latest_snapshot_at(conn: Connection) -> datetime | None:
    """When ranking last ran, or None if it never has."""
    row = conn.execute("SELECT max(computed_at) FROM ranking_snapshots").fetchone()
    return None if row is None else row[0]


def reliability_pairs(conn: Connection) -> dict[UUID, list[tuple[OutcomeKind, OutcomeKind]]]:
    """(agent's claimed outcome, observed outcome) per reporter, where both exist."""
    pairs: dict[UUID, list[tuple[OutcomeKind, OutcomeKind]]] = defaultdict(list)
    rows = conn.execute(
        "SELECT r.reporter_id, o.evidence->>'agent_outcome', o.outcome::text "
        "FROM counted_outcomes o JOIN counted_retrievals r ON r.id = o.retrieval_id "
        "WHERE o.evidence->>'outcome_source' = 'hook' AND o.evidence ? 'agent_outcome'"
    ).fetchall()
    for reporter_id, claimed, observed in rows:
        pairs[reporter_id].append((claimed, observed))
    return pairs


def set_reliabilities(conn: Connection, values: dict[UUID, float | None]) -> None:
    """Store each reporter's reliability; reporters not listed become NULL (unknown)."""
    conn.execute("UPDATE reporters SET reliability = NULL WHERE reliability IS NOT NULL")
    with conn.cursor() as cursor:
        cursor.executemany(
            "UPDATE reporters SET reliability = %s WHERE id = %s",
            [(value, reporter_id) for reporter_id, value in values.items() if value is not None],
        )
