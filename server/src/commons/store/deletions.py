from datetime import datetime
from uuid import UUID

from commons.store.connection import Connection

# One logged deletion: (id, created_at, requested_by, entry_ids).
LoggedDeletion = tuple[UUID, datetime, str, list[UUID]]

# Every text field goes, with what code derived from it (anchors, signature, the fix's
# library version, the passing check, the writing agent; content_hash follows deleted_at).
# The environment keeps only the language, cut to "name major.minor" (no libraries, no tool),
# so per-language figures still add up. A new column fails test_deletion until it is erased
# here or kept there.
_ERASE_ENTRIES = """
UPDATE entries SET deleted_at = coalesce(deleted_at, now()),
    symptom = '', cause = '', fix = '', repro = NULL, aliases = '{}',
    failed_approaches = '{}', anchors = '[]', error_signature_hash = NULL,
    observed_signature = NULL,
    applies_to_versions = NULL, verification = NULL, author_agent = NULL, docs_say = NULL,
    environment = jsonb_strip_nulls(jsonb_build_object('language',
        substring(environment->>'language' from '^\\S+ \\d+(?:\\.\\d+)?')))
WHERE id = ANY(%(ids)s)
"""
_ERASE_REVISIONS = """
UPDATE entry_revisions SET symptom = '', cause = '', fix = '', repro = NULL, reason = NULL,
    environment = jsonb_strip_nulls(jsonb_build_object('language',
        substring(environment->>'language' from '^\\S+ \\d+(?:\\.\\d+)?')))
WHERE entry_id = ANY(%(ids)s)
"""
# Reviewers' notes can quote the entry. A merge's "duplicate of <id>" names no text and the
# proposal funnel counts merges by it, so it stays.
_ERASE_REVIEW_NOTES = """
UPDATE reviews SET reason = NULL
WHERE entry_id = ANY(%(ids)s) AND reason IS NOT NULL AND reason NOT LIKE 'duplicate of %%'
"""
# A merge copies the duplicate's symptom into the canonical entry's aliases, which search
# indexes, and records it in alias_sources (MIT-989). Take back only the wording a deleted
# entry supplied, unless a source not being deleted supplies it too, and drop the source rows
# (they hold the text). The main statement sees alias_sources as it was before the DELETE.
_ERASE_ALIAS_COPIES = """
WITH gone AS (
    DELETE FROM alias_sources
    WHERE source_entry_id = ANY(%(ids)s) OR canonical_id = ANY(%(ids)s)
    RETURNING canonical_id, alias
)
UPDATE entries c SET aliases = ARRAY(
    SELECT a FROM unnest(c.aliases) a
    WHERE a <> ALL(g.texts) OR EXISTS (
        SELECT 1 FROM alias_sources s
        WHERE s.canonical_id = c.id AND s.alias = a AND s.source_entry_id <> ALL(%(ids)s)
    )
)
FROM (SELECT canonical_id, array_agg(alias) AS texts FROM gone GROUP BY 1) g
WHERE c.id = g.canonical_id
"""
_ERASE_TRACES = """
UPDATE traces SET content = '' WHERE entry_id = ANY(%(ids)s)
    OR id IN (SELECT trace_id FROM entries WHERE id = ANY(%(ids)s))
"""


def live_entries_of(conn: Connection, reporter_id: UUID, entry_id: UUID | None) -> list[UUID]:
    """Return the reporter's entries not yet deleted: all, or just `entry_id` if theirs."""
    rows = conn.execute(
        "SELECT id FROM entries WHERE created_by = %s AND deleted_at IS NULL "
        "AND (%s::uuid IS NULL OR id = %s) ORDER BY created_at, id",
        (reporter_id, entry_id, entry_id),
    )
    return [found for (found,) in rows]


def erase(conn: Connection, entry_ids: list[UUID]) -> None:
    """Empty every text the entries have, in every table, and mark them deleted."""
    for statement in (
        _ERASE_ALIAS_COPIES,
        _ERASE_TRACES,
        _ERASE_REVIEW_NOTES,
        _ERASE_REVISIONS,
        _ERASE_ENTRIES,
    ):
        conn.execute(statement, {"ids": entry_ids})


def log_deletion(conn: Connection, entry_ids: list[UUID], requested_by: str) -> None:
    """Record the deletion by entry id, so a restored backup can re-apply it."""
    conn.execute(
        "INSERT INTO deletions (requested_by, entry_ids) VALUES (%s, %s)",
        (requested_by, entry_ids),
    )


def deletion_log(conn: Connection) -> list[LoggedDeletion]:
    """Return every logged deletion, oldest first."""
    return conn.execute(
        "SELECT id, created_at, requested_by, entry_ids FROM deletions ORDER BY created_at, id"
    ).fetchall()


def copy_log(conn: Connection, log: list[LoggedDeletion]) -> None:
    """Add the log rows this database lacks (a restored backup predates them)."""
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO deletions (id, created_at, requested_by, entry_ids) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
            log,
        )


def not_yet_erased(conn: Connection, entry_ids: list[UUID]) -> list[UUID]:
    """Return those of `entry_ids` that exist here and are not deleted."""
    rows = conn.execute(
        "SELECT id FROM entries WHERE id = ANY(%s) AND deleted_at IS NULL", (entry_ids,)
    )
    return [found for (found,) in rows]
