"""Difficulty per error signature (MIT-964, migration 0043): its episodes and its scores."""

from collections.abc import Sequence
from datetime import datetime

from commons.domain.difficulty import Episode, SignatureDifficulty
from commons.store.connection import Connection

# Solved: a recovery (not flaky) counts once for each error signature it failed with.
# Abandoned: censored at its attempts. The model is the task's, as Stop last saw it.
_EPISODES = """
SELECT s.signature, coalesce(m.name, ''), v.attempts, true,
       extract(epoch FROM v.passed_at - v.first_failed_at)::float, v.command_length
FROM counted_recoveries v CROSS JOIN LATERAL unnest(v.error_signature_hashes) AS s (signature)
JOIN tasks t ON t.id = v.task_id LEFT JOIN models m ON m.id = t.model_id
WHERE NOT v.flaky
UNION ALL
SELECT a.error_signature_hash, coalesce(m.name, ''), a.attempts, false,
       extract(epoch FROM a.last_failed_at - a.first_failed_at)::float, NULL
FROM counted_abandoned_checks a
JOIN tasks t ON t.id = a.task_id LEFT JOIN models m ON m.id = t.model_id
"""


def episodes(conn: Connection) -> list[Episode]:
    """Every counted episode with an error signature."""
    return [Episode(*row) for row in conn.execute(_EPISODES).fetchall()]


def replace_difficulty(
    conn: Connection, computed_at: datetime, rows: Sequence[SignatureDifficulty]
) -> None:
    """Replace the stored difficulty of every signature with `rows`."""
    conn.execute("DELETE FROM signature_difficulty")
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO signature_difficulty (error_signature_hash, computed_at, episodes, "
            "solved, mean_attempts, difficulty, median_seconds_to_fix) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    row.signature,
                    computed_at,
                    row.episodes,
                    row.solved,
                    row.mean_attempts,
                    row.difficulty,
                    row.median_seconds_to_fix,
                )
                for row in rows
            ],
        )
