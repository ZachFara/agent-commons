"""`commons rank`: write ranking snapshots (DESIGN.md §7, decision 0017)."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from commons.ranking.difficulty import command_length_signal, difficulty
from commons.ranking.reliability import reliability
from commons.ranking.score import score
from commons.service.fallback import promote
from commons.service.lifecycle import auto_retire
from commons.service.trust import confirm_by_outcomes, update_trust_levels
from commons.store.connection import Connection
from commons.store.difficulty import episodes, replace_difficulty
from commons.store.ranking import (
    entry_stats,
    latest_snapshot_at,
    outcome_samples,
    reliability_pairs,
    set_reliabilities,
    write_snapshot,
)

STALE_AFTER = timedelta(hours=24)


def rank(conn: Connection) -> tuple[int, list[UUID], list[UUID]]:
    """Recompute reliability, then snapshot entries' scores and signatures' difficulty.

    Difficulty per error signature is MIT-964. Returns how many snapshots were written, and
    the entries retired automatically and those sent back to the queue flagged (MIT-1029),
    which happens before reopening.
    Reliability (reporter weighting) is measured, but no score depends on it: credited
    verdicts never rest on what an agent says (MIT-1024).
    """
    computed_at = datetime.now(UTC)
    with conn.transaction():
        pairs = reliability_pairs(conn)
        set_reliabilities(conn, {reporter: reliability(p) for reporter, p in pairs.items()})
        update_trust_levels(conn)
        retired, flagged = auto_retire(conn)
        confirm_by_outcomes(conn)
        promote(conn)  # fallback entries that earned a review (MIT-966)
        samples = outcome_samples(conn)
        stats = entry_stats(conn)
        for entry_id, retrievals_30d, used_rate in stats:
            evidence = samples.get(entry_id, [])
            success_rate = sum(s.success for s in evidence) / len(evidence) if evidence else None
            write_snapshot(
                conn,
                entry_id,
                computed_at,
                (score(evidence), retrievals_30d, used_rate, success_rate),
            )
        replace_difficulty(conn, computed_at, difficulty(episodes(conn)))
    return len(stats), retired, flagged


def difficulty_check(conn: Connection) -> tuple[int, int, float | None]:
    """(signatures ranked, solved episodes with a command length, command length's signal).

    The signal is `command_length_signal`'s partial correlation, for `commons rank` to report.
    """
    found = episodes(conn)
    tested, signal = command_length_signal(found)
    return len({episode.signature for episode in found}), tested, signal


def ranking_is_stale(conn: Connection, now: datetime | None = None) -> bool:
    """Whether the newest snapshot is older than STALE_AFTER (or there is none)."""
    latest = latest_snapshot_at(conn)
    return latest is None or (now or datetime.now(UTC)) - latest > STALE_AFTER
