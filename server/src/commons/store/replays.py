"""Attribution model D's rows (MIT-961): candidates, claims, pairs and the `replay` verdict.

A replay's verdict row is written when it starts (result `unknown`, evidence `running`), so a
day's count and a second sampler both see it; its evidence holds what it spent.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from commons.domain.outcomes import VerdictResult
from commons.domain.replay import REPLAY_VERSION, Candidate, Reason
from commons.store.connection import Connection
from commons.store.counterfactuals import CounterfactualRun, record_run

HIGH_IMPACT = 10  # retrievals of the entry, in all
RECENT_DAYS = 14  # the window a rising harmful rate is measured in
REPLAYABLE_DAYS = 30  # transcripts and spools older than this are usually gone

# Retrievals not yet replayed (one per task and entry, the pair's key), with their reasons.
# `poisoned`: risk findings, or a diff_check harmful share higher in the last RECENT_DAYS than
# before (no older verdicts counts as a share of 0), with at least two recent harmful verdicts.
_CANDIDATES = """
WITH entry_stats AS (
    SELECT r.entry_id, count(*) AS retrievals,
        count(*) FILTER (WHERE v.result = 'harmful' AND v.created_at >= %(recent)s) AS new_bad,
        count(*) FILTER (WHERE v.result IN ('helpful', 'harmful')
            AND v.created_at >= %(recent)s) AS new_all,
        count(*) FILTER (WHERE v.result = 'harmful' AND v.created_at < %(recent)s) AS old_bad,
        count(*) FILTER (WHERE v.result IN ('helpful', 'harmful')
            AND v.created_at < %(recent)s) AS old_all
    FROM counted_retrievals r LEFT JOIN counted_attribution_verdicts v
        ON v.retrieval_id = r.id AND v.attribution_model = 'diff_check'
    GROUP BY r.entry_id
)
SELECT DISTINCT ON (r.task_id, r.entry_id) r.id, r.created_at,
    EXISTS (SELECT 1 FROM counted_attribution_verdicts a JOIN counted_attribution_verdicts b
        ON b.retrieval_id = a.retrieval_id WHERE a.retrieval_id = r.id
        AND a.attribution_model = 'event_rule' AND b.attribution_model = 'diff_check'
        AND a.result <> b.result AND 'unknown' NOT IN (a.result, b.result)) AS disputed,
    jsonb_array_length(e.risk_report->'findings') > 0
        OR (s.new_bad >= 2
            AND (s.old_all = 0 OR s.new_bad * s.old_all > s.old_bad * s.new_all)) AS poisoned,
    s.retrievals >= %(high)s AS high_impact
FROM counted_retrievals r
JOIN tasks t ON t.id = r.task_id
JOIN entries e ON e.id = r.entry_id AND e.deleted_at IS NULL
JOIN entry_stats s ON s.entry_id = r.entry_id
WHERE r.injected AND r.created_at >= %(since)s
AND NOT EXISTS (SELECT 1 FROM counted_attribution_verdicts v
    JOIN counted_retrievals x ON x.id = v.retrieval_id
    WHERE v.attribution_model = 'replay' AND x.task_id = r.task_id AND x.entry_id = r.entry_id)
AND NOT EXISTS (SELECT 1 FROM counterfactual_runs c
    WHERE c.task_id = r.task_id AND c.entry_id = r.entry_id)
ORDER BY r.task_id, r.entry_id, r.created_at
"""


def candidates(conn: Connection, now: datetime) -> list[Candidate]:
    """Return the retrievals that could be replayed, with what makes each one matter."""
    rows = conn.execute(
        _CANDIDATES,
        {
            "recent": now - timedelta(days=RECENT_DAYS),
            "since": now - timedelta(days=REPLAYABLE_DAYS),
            "high": HIGH_IMPACT,
        },
    ).fetchall()
    found = []
    for retrieval_id, retrieved_at, *flags in rows:
        named: tuple[Reason, ...] = ("disputed", "poisoned", "high_impact")
        reasons = frozenset(reason for reason, flag in zip(named, flags, strict=True) if flag)
        found.append(Candidate(retrieval_id, reasons, retrieved_at))
    return found


def spent_today(conn: Connection, now: datetime) -> tuple[int, int]:
    """Return how many replays the last 24 hours started, and the tokens they spent."""
    row = conn.execute(
        "SELECT count(*), coalesce(sum((evidence->>'tokens')::bigint), 0) "
        "FROM counted_attribution_verdicts WHERE attribution_model = 'replay' "
        "AND created_at > %s - interval '1 day'",
        (now,),
    ).fetchone()
    return (0, 0) if row is None else (int(row[0]), int(row[1]))


@dataclass(frozen=True)
class ReplayTarget:
    """A retrieval to replay: its pair key, the session, and the check it answered."""

    task_id: UUID
    entry_id: UUID
    session_id: str
    model: str | None
    retrieved_at: datetime
    check_key: str | None  # the command that was failing, as the hooks keyed it


# The check: the command run that cued the push, else the task's latest failed command run
# before the retrieval.
_TARGET = """
SELECT r.task_id, r.entry_id, t.session_id, nullif(m.name, 'unknown') AS model,
    r.created_at AS retrieved_at,
    coalesce(c.data->>'key', (SELECT f.data->>'key' FROM task_events f
        WHERE f.task_id = r.task_id AND f.kind = 'command_run' AND f.created_at <= r.created_at
        AND coalesce((f.data->>'exit_code')::int, 0) <> 0
        ORDER BY f.created_at DESC LIMIT 1)) AS check_key
FROM counted_retrievals r
JOIN tasks t ON t.id = r.task_id
LEFT JOIN models m ON m.id = t.model_id
LEFT JOIN task_events c ON c.id = r.check_event_id
WHERE r.id = %s
"""


def replay_target(conn: Connection, retrieval_id: UUID) -> ReplayTarget | None:
    """Return what a replay of the retrieval needs; None if it isn't a counted task's."""
    with conn.cursor(row_factory=class_row(ReplayTarget)) as cursor:
        cursor.execute(_TARGET, (retrieval_id,))
        return cursor.fetchone()


def start_replay(conn: Connection, retrieval_id: UUID, reasons: tuple[Reason, ...]) -> bool:
    """Claim the retrieval for a replay; False if one was already started."""
    cursor = conn.execute(
        "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version, "
        "result, used_for_credit, evidence) VALUES (%s, 'replay', %s, 'unknown', false, %s) "
        "ON CONFLICT (retrieval_id, attribution_model, model_version) DO NOTHING RETURNING id",
        (retrieval_id, REPLAY_VERSION, Jsonb({"status": "running", "reasons": list(reasons)})),
    )
    return cursor.fetchone() is not None


def finish_replay(
    conn: Connection,
    retrieval_id: UUID,
    result: VerdictResult,
    *,
    check_passed: bool | None,
    evidence: dict[str, object],
    pair: tuple[CounterfactualRun, CounterfactualRun] | None,
) -> None:
    """Write the replay's verdict over its claim, and its two runs if both arms ran."""
    with conn.transaction():
        conn.execute(
            "UPDATE attribution_verdicts SET result = %s, check_passed = %s, "
            "evidence = evidence || %s WHERE retrieval_id = %s "
            "AND attribution_model = 'replay' AND model_version = %s",
            (result, check_passed, Jsonb(evidence), retrieval_id, REPLAY_VERSION),
        )
        for run in pair or ():
            record_run(conn, run)
