"""Fallback lookups and the provisional entries they write (MIT-966, migration 0045)."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg.rows import class_row

from commons.domain.fallback import ErrorKind, FallbackSource
from commons.store.connection import Connection


@dataclass(frozen=True)
class Lookup:
    """A cached lookup: the entry it wrote (None if no source answered) and when."""

    entry_id: UUID | None
    checked_at: datetime


def cached_lookup(conn: Connection, signature: str) -> Lookup | None:
    """Return the lookup for this error signature, or None if it was never looked up."""
    with conn.cursor(row_factory=class_row(Lookup)) as cursor:
        cursor.execute(
            "SELECT entry_id, updated_at AS checked_at FROM fallback_lookups WHERE signature = %s",
            (signature,),
        )
        return cursor.fetchone()


@dataclass(frozen=True)
class Answer:
    """Where a lookup's entry came from."""

    entry_id: UUID
    source: FallbackSource
    url: str


def record_lookup(
    conn: Connection, signature: str, kind: ErrorKind, package: str, answer: Answer | None
) -> None:
    """Store (or refresh) a lookup and the entry it wrote, if any."""
    entry_id, source, url = (answer.entry_id, answer.source, answer.url) if answer else (None,) * 3
    conn.execute(
        "INSERT INTO fallback_lookups (signature, error_kind, package, entry_id, source, url) "
        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (signature) DO UPDATE SET "
        "entry_id = EXCLUDED.entry_id, source = EXCLUDED.source, url = EXCLUDED.url, "
        "updated_at = now()",
        (signature, kind, package, entry_id, source, url),
    )


def make_provisional(conn: Connection, entry_id: UUID) -> None:
    """Hold a fallback entry back: pending, out of search and out of the review queue.

    `IN_QUEUE` takes provisional entries only when sampled, and search only approved ones,
    so the entry is shown only by the fallback path until it earns its review.
    """
    conn.execute("UPDATE entries SET provisional = true WHERE id = %s", (entry_id,))


def live_answer(conn: Connection, entry_id: UUID) -> Answer | None:
    """Return the entry's source if it may still be shown: not rejected, retired or deleted."""
    with conn.cursor(row_factory=class_row(Answer)) as cursor:
        cursor.execute(
            "SELECT f.entry_id, f.source, f.url FROM fallback_lookups f "
            "JOIN entries e ON e.id = f.entry_id WHERE f.entry_id = %s "
            "AND e.status IN ('pending', 'approved') AND e.deleted_at IS NULL "
            "AND e.superseded_by IS NULL",
            (entry_id,),
        )
        return cursor.fetchone()


# Helpful credited verdicts on the injected fallback retrievals of each fallback entry still
# held back. A held-out retrieval was never seen, so it earns nothing.
_EVIDENCE = """
SELECT f.entry_id, count(DISTINCT r.id) AS helpful,
       count(DISTINCT r.reporter_id) AS reporters
FROM fallback_lookups f
JOIN entries e ON e.id = f.entry_id
JOIN counted_retrievals r ON r.entry_id = f.entry_id AND r.injected
JOIN counted_attribution_verdicts v ON v.retrieval_id = r.id
WHERE e.status = 'pending' AND e.provisional AND NOT e.sampled AND NOT e.human_reviewed
  AND e.deleted_at IS NULL AND v.used_for_credit AND v.result = 'helpful'
GROUP BY f.entry_id
HAVING count(DISTINCT r.id) >= %s AND count(DISTINCT r.reporter_id) >= %s
"""


def promote_earned(conn: Connection, helpful: int, reporters: int) -> list[UUID]:
    """Send held-back fallback entries with enough evidence to the review queue.

    Sampling puts a provisional entry in `IN_QUEUE`; the record (helpful verdicts and
    reporters) goes into the entry's environment, which the queue card shows.
    """
    promoted = conn.execute(_EVIDENCE, (helpful, reporters)).fetchall()
    for entry_id, count, distinct in promoted:
        conn.execute(
            "UPDATE entries SET sampled = true, environment = jsonb_set(environment, "
            "'{fallback,record}', jsonb_build_object('helpful', %s::int, 'reporters', %s::int)) "
            "WHERE id = %s",
            (count, distinct, entry_id),
        )
    return [entry_id for entry_id, _, _ in promoted]


@dataclass(frozen=True)
class SourceRate:
    """How one kind of outside source did when its summaries were injected."""

    source: FallbackSource
    injected: int
    helpful: int
    harmful: int


_RATES = """
SELECT f.source, count(DISTINCT r.id) AS injected,
       count(DISTINCT r.id) FILTER (WHERE v.result = 'helpful') AS helpful,
       count(DISTINCT r.id) FILTER (WHERE v.result = 'harmful') AS harmful
FROM fallback_lookups f
JOIN counted_retrievals r ON r.entry_id = f.entry_id AND r.path = 'fallback' AND r.injected
LEFT JOIN counted_attribution_verdicts v ON v.retrieval_id = r.id AND v.used_for_credit
WHERE r.created_at > now() - make_interval(days => %s)
GROUP BY f.source ORDER BY f.source
"""


def source_rates(conn: Connection, days: int) -> list[SourceRate]:
    """Per source kind: injected fallback retrievals in the window, helpful and harmful."""
    with conn.cursor(row_factory=class_row(SourceRate)) as cursor:
        cursor.execute(_RATES, (days,))
        return cursor.fetchall()
