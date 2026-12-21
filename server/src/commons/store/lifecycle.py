from typing import Any
from uuid import UUID

from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from commons.domain.decay import UsedOutcome
from commons.domain.entries import Proposal
from commons.domain.errors import NotFoundError
from commons.domain.lifecycle import AUTO_RETIRED_FLAG, CreditedVerdict, FixedIn
from commons.store.connection import Connection
from commons.store.decay import asked_versions
from commons.store.insights import _RETRIEVALS_OF_SEARCH

# Every credited verdict (layered, 0063) in the last `days` days that decided helpful or
# harmful on a live approved entry, since its latest human review or reopen; with the using
# model and the asker's libraries, as for decay flags, for the version rule (MIT-1029). In a
# shared store only verdicts that can't be cheaply faked count: never the author's, and only
# replay (the server's own) or a reporter at trust level 1 or above, so new pseudonyms can't
# retire an entry. `shared` is false only for a store of one reporter (`single_reporter`).
_SINCE_REVIEW = """coalesce((SELECT max(rv.created_at) FROM reviews rv
    WHERE rv.entry_id = e.id AND (rv.source = 'human' OR rv.decision = 'reopen')), '-infinity')"""
_LIVE = "e.status = 'approved' AND e.deleted_at IS NULL AND e.superseded_by IS NULL"
_RECENT = "v.created_at > now() - make_interval(days => %(days)s)"
_CREDITED = sql.SQL("""
SELECT e.id, e.created_by, e.human_reviewed, r.reporter_id,
       trim(m.name || ' ' || m.version), m.created_at, v.created_at, v.result = 'helpful',
       e.environment->'libraries', s.environment->'libraries'
FROM credited_verdicts v
JOIN counted_retrievals r ON r.id = v.retrieval_id
JOIN reporters p ON p.id = r.reporter_id
JOIN entries e ON e.id = r.entry_id JOIN models m ON m.id = r.model_id
LEFT JOIN counted_searches s ON {linked}
WHERE {live} AND v.result IN ('helpful', 'harmful') AND {recent}
  AND (NOT %(shared)s OR (r.reporter_id <> e.created_by
       AND (v.attribution_model = 'replay' OR p.trust_level >= 1)))
  AND v.created_at > {since}
""").format(
    linked=_RETRIEVALS_OF_SEARCH,
    live=sql.SQL(_LIVE),
    recent=sql.SQL(_RECENT),
    since=sql.SQL(_SINCE_REVIEW),
)

# Live approved entries with no credited helpful verdict in the last `days` days, that are
# older than that and had no human review or reopen in them (a restore starts over). In a
# shared store only the verdicts `_CREDITED` counts keep an entry alive: not the author's own,
# and not a TL0 pseudonym's unless replay made it.
_UNHELPFUL = (
    """
SELECT e.id, e.created_by, e.human_reviewed FROM entries e
WHERE {live} AND greatest(e.created_at, {since}) < now() - make_interval(days => %(days)s)
  AND NOT EXISTS (SELECT 1 FROM credited_verdicts v
      JOIN counted_retrievals r ON r.id = v.retrieval_id
      JOIN reporters p ON p.id = r.reporter_id
      WHERE r.entry_id = e.id AND v.result = 'helpful' AND {recent}
        AND (NOT %(shared)s OR (r.reporter_id <> e.created_by
             AND (v.attribution_model = 'replay' OR p.trust_level >= 1))))
""".replace("{live}", _LIVE)
    .replace("{since}", _SINCE_REVIEW)
    .replace("{recent}", _RECENT)
)

# Entries the automatic rules retired or flagged that no human has acted on since: their
# latest review is an automatic retire, or a reopen whose reason starts with the flag.
_AUTO_RETIRED = """
SELECT e.id, e.symptom, v.reason, v.created_at
FROM entries e
JOIN LATERAL (SELECT decision, source, reason, created_at FROM reviews
              WHERE entry_id = e.id ORDER BY created_at DESC LIMIT 1) v
    ON v.source = 'auto' AND (v.decision = 'retire'
        OR (v.decision = 'reopen' AND starts_with(v.reason, %(flag)s)))
WHERE e.status IN ('retired', 'pending') AND e.deleted_at IS NULL
ORDER BY v.created_at DESC
"""


def locked_entry(conn: Connection, entry_id: UUID) -> dict[str, Any]:
    """Return the entry's status, revision, symptom, failed approaches and docs_say, locked."""
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "SELECT status::text AS status, revision, symptom, failed_approaches, docs_say "
            "FROM entries "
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


def single_reporter(conn: Connection) -> bool:
    """Whether the store has at most one reporter: one person's memory, not a shared store."""
    row = conn.execute("SELECT count(*) <= 1 FROM reporters").fetchone()
    return bool(row and row[0])


def credited_verdicts(conn: Connection, days: int, *, shared: bool) -> list[CreditedVerdict]:
    """Credited verdicts of the last `days` days that can count to retire an entry."""
    rows = conn.execute(_CREDITED, {"days": days, "shared": shared}).fetchall()
    return [
        CreditedVerdict(
            entry_id,
            author,
            human,
            reporter,
            UsedOutcome(model, seen, at, helpful, asked_versions(libraries, asked)),
        )
        for entry_id, author, human, reporter, model, seen, at, helpful, libraries, asked in rows
    ]


def unhelpful_entries(
    conn: Connection, days: int, *, shared: bool
) -> list[tuple[UUID, UUID, bool]]:
    """(entry, author, human-reviewed) of live entries nothing credited helpful in `days` days."""
    rows = conn.execute(_UNHELPFUL, {"days": days, "shared": shared}).fetchall()
    return [(row[0], row[1], row[2]) for row in rows]


def auto_retired(conn: Connection) -> list[dict[str, Any]]:
    """Entries the automatic rules retired or flagged that no human has acted on, newest first."""
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(_AUTO_RETIRED, {"flag": AUTO_RETIRED_FLAG})
        return cursor.fetchall()
