"""The holdout's arms (MIT-958): pushes with a known check, by path and by shown or withheld."""

from uuid import UUID

from commons.domain.holdout import HOLDOUT_VERSION
from commons.store.connection import Connection

# Only pushes the holdout drew for at a rate above 0: a task with the holdout off has no
# withheld arm, and its shown pushes would tilt the comparison toward its sessions.
_ARMS = """
SELECT r.path, r.injected, count(*), count(*) FILTER (WHERE v.check_passed)
FROM counted_attribution_verdicts v JOIN counted_retrievals r ON r.id = v.retrieval_id
WHERE v.attribution_model = 'holdout' AND v.model_version = %(version)s
  AND v.check_passed IS NOT NULL AND r.holdout_rate > 0
  AND (%(entry)s::uuid IS NULL OR r.entry_id = %(entry)s::uuid)
GROUP BY r.path, r.injected
"""
_ENTRY_ARMS = _ARMS.replace("r.path", "r.entry_id::text")  # the same arms, per entry


def holdout_arms(conn: Connection, entry_id: UUID | None) -> list[tuple[str, bool, int, int]]:
    """Return (path, shown, pushes, passed) for every arm, for one entry or all of them."""
    return conn.execute(_ARMS, {"version": HOLDOUT_VERSION, "entry": entry_id}).fetchall()


def entry_arms(conn: Connection) -> list[tuple[str, bool, int, int]]:
    """Return (entry id, shown, pushes, passed) for every entry's arms."""
    return conn.execute(_ENTRY_ARMS, {"version": HOLDOUT_VERSION, "entry": None}).fetchall()


def pushes_without_holdout(conn: Connection) -> int:
    """Count the last 30 days' pushes drawn with the holdout turned off, for status to flag."""
    row = conn.execute(
        "SELECT count(*) FROM counted_retrievals "
        "WHERE holdout_rate = 0 AND created_at > now() - interval '30 days'"
    ).fetchone()
    return 0 if row is None else int(row[0])
