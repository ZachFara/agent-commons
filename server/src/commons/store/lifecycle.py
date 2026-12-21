from typing import Any
from uuid import UUID

from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from commons.domain.decay import UsedOutcome
from commons.domain.entries import Proposal
from commons.domain.errors import NotFoundError
from commons.domain.lifecycle import CreditedVerdict, FixedIn
from commons.store.connection import Connection
from commons.store.decay import asked_versions
from commons.store.insights import _RETRIEVALS_OF_SEARCH

# Every credited verdict (layered, 0063) that decided helpful or harmful on a live approved
# entry, since its latest human review or reopen, from reporters other than its author unless
# `own` (a local store, where one reporter is the whole machine); with the using model and the
# asker's libraries, as for decay flags, for the version rule (MIT-1029).
_SINCE_REVIEW = """coalesce((SELECT max(rv.created_at) FROM reviews rv
    WHERE rv.entry_id = e.id AND (rv.source = 'human' OR rv.decision = 'reopen')), '-infinity')"""
_LIVE = "e.status = 'approved' AND e.deleted_at IS NULL AND e.superseded_by IS NULL"
_CREDITED = sql.SQL("""
SELECT e.id, e.created_by, r.reporter_id, v.created_at > now() - make_interval(days => %(days)s),
       trim(m.name || ' ' || m.version), m.created_at, v.created_at, v.result = 'helpful',
       e.environment->'libraries', s.environment->'libraries'
FROM credited_verdicts v
JOIN counted_retrievals r ON r.id = v.retrieval_id
JOIN entries e ON e.id = r.entry_id JOIN models m ON m.id = r.model_id
LEFT JOIN counted_searches s ON {linked}
WHERE {live} AND v.result IN ('helpful', 'harmful')
  AND (%(own)s OR r.reporter_id <> e.created_by)
  AND v.created_at > {since}
""").format(linked=_RETRIEVALS_OF_SEARCH, live=sql.SQL(_LIVE), since=sql.SQL(_SINCE_REVIEW))

# Live approved entries with no credited helpful verdict in the last `days` days, that are
# older than that and had no human review or reopen in them (a restore starts over).
_UNHELPFUL = """
SELECT e.id, e.created_by FROM entries e
WHERE {live} AND greatest(e.created_at, {since}) < now() - make_interval(days => %(days)s)
  AND NOT EXISTS (SELECT 1 FROM credited_verdicts v
      JOIN counted_retrievals r ON r.id = v.retrieval_id
      WHERE r.entry_id = e.id AND v.result = 'helpful'
        AND v.created_at > now() - make_interval(days => %(days)s))
""".replace("{live}", _LIVE).replace("{since}", _SINCE_REVIEW)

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


def credited_verdicts(conn: Connection, days: int, *, own: bool) -> list[CreditedVerdict]:
    """Credited verdicts that can retire an entry; `recent` marks those within `days`.

    With `own`, the author's own retrievals count too (a local store).
    """
    rows = conn.execute(_CREDITED, {"days": days, "own": own}).fetchall()
    return [
        CreditedVerdict(
            entry_id,
            author,
            reporter,
            recent,
            UsedOutcome(model, seen, at, helpful, asked_versions(libraries, asked)),
        )
        for entry_id, author, reporter, recent, model, seen, at, helpful, libraries, asked in rows
    ]


def unhelpful_entries(conn: Connection, days: int) -> list[tuple[UUID, UUID]]:
    """(entry, author) of live entries no credited verdict found helpful in `days` days."""
    return [(row[0], row[1]) for row in conn.execute(_UNHELPFUL, {"days": days}).fetchall()]


def auto_retired(conn: Connection) -> list[dict[str, Any]]:
    """Entries the harmful-rate rule retired and no human has restored, newest first."""
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(_AUTO_RETIRED)
        return cursor.fetchall()
