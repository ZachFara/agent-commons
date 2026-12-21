from typing import Any
from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from commons.domain.entries import Proposal
from commons.domain.errors import NotFoundError
from commons.domain.lifecycle import FixedIn
from commons.store.connection import Connection

# Per live approved entry: its credited verdicts (layered, 0063) that decided helpful or
# harmful in the window, since the latest human review or reopen, from reporters other than
# its author; and how many reporters the harmful ones came from (MIT-1029).
_HARMFUL_EVIDENCE = """
SELECT e.id, e.created_by, count(*) FILTER (WHERE v.result = 'harmful'), count(*),
       count(DISTINCT r.reporter_id) FILTER (WHERE v.result = 'harmful')
FROM credited_verdicts v
JOIN counted_retrievals r ON r.id = v.retrieval_id
JOIN entries e ON e.id = r.entry_id
WHERE e.status = 'approved' AND e.deleted_at IS NULL AND e.superseded_by IS NULL
  AND v.result IN ('helpful', 'harmful') AND r.reporter_id <> e.created_by
  AND v.created_at > now() - make_interval(days => %(days)s)
  AND v.created_at > coalesce((SELECT max(rv.created_at) FROM reviews rv
      WHERE rv.entry_id = e.id AND (rv.source = 'human' OR rv.decision = 'reopen')), '-infinity')
GROUP BY e.id, e.created_by
"""

# Entries still retired by the automatic rule: their latest review is an automatic retire.
_AUTO_RETIRED = """
SELECT e.id, e.symptom, v.reason, v.created_at
FROM entries e
JOIN LATERAL (SELECT decision, source, reason, created_at FROM reviews
              WHERE entry_id = e.id ORDER BY created_at DESC LIMIT 1) v
    ON v.decision = 'retire' AND v.source = 'auto'
WHERE e.status = 'retired' AND e.deleted_at IS NULL
ORDER BY v.created_at DESC
"""


def locked_entry(conn: Connection, entry_id: UUID) -> dict[str, Any]:
    """Return the entry's status, revision and failed approaches, locking the row."""
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "SELECT status::text AS status, revision, failed_approaches FROM entries "
            "WHERE id = %s FOR UPDATE",
            (entry_id,),
        )
        row = cursor.fetchone()
    if row is None:
        msg = f"No entry {entry_id}."
        raise NotFoundError(msg)
    return row


def add_revision(
    conn: Connection,
    entry_id: UUID,
    revision: int,
    content: tuple[Proposal, dict[str, object]],
    edit: tuple[str, str, str],
) -> None:
    """Store a new version of the entry and make it current.

    `content` is (text, redaction report); `edit` is (source, editor, reason).
    """
    text, redaction_report = content
    source, edited_by, reason = edit
    conn.execute(
        "INSERT INTO entry_revisions (entry_id, revision, symptom, environment, cause, fix, "
        "repro, domains, source, edited_by, reason, redaction_report) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            entry_id,
            revision,
            text.symptom,
            Jsonb(text.environment),
            text.cause,
            text.fix,
            text.repro,
            list(text.domains),
            source,
            edited_by,
            reason,
            Jsonb(redaction_report),
        ),
    )
    conn.execute(
        "UPDATE entries SET symptom = %s, environment = %s, cause = %s, fix = %s, repro = %s, "
        "domains = %s, redaction_report = %s, revision = %s WHERE id = %s",
        (
            text.symptom,
            Jsonb(text.environment),
            text.cause,
            text.fix,
            text.repro,
            list(text.domains),
            Jsonb(redaction_report),
            revision,
            entry_id,
        ),
    )


def set_retirement(
    conn: Connection, entry_id: UUID, fixed_in: FixedIn | None, superseded_by: UUID | None
) -> None:
    """Record what replaced or fixed the entry (both NULL when restoring)."""
    conn.execute(
        "UPDATE entries SET fixed_in = %s, superseded_by = %s WHERE id = %s",
        (Jsonb(fixed_in.as_json()) if fixed_in else None, superseded_by, entry_id),
    )


def entry_status(conn: Connection, entry_id: UUID) -> str | None:
    """Return the entry's status, or None if it doesn't exist."""
    row = conn.execute("SELECT status::text FROM entries WHERE id = %s", (entry_id,)).fetchone()
    return None if row is None else str(row[0])


def harmful_evidence(conn: Connection, days: int) -> list[tuple[UUID, UUID, int, int, int]]:
    """(entry, author, harmful, decided, harmful reporters) per entry with credited verdicts."""
    rows = conn.execute(_HARMFUL_EVIDENCE, {"days": days}).fetchall()
    return [(row[0], row[1], row[2], row[3], row[4]) for row in rows]


def auto_retired(conn: Connection) -> list[dict[str, Any]]:
    """Entries the harmful-rate rule retired and no human has restored, newest first."""
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(_AUTO_RETIRED)
        return cursor.fetchall()
