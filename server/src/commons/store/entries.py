from typing import Any
from uuid import UUID

from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from commons.domain.entries import TRIGGER_OF_SOURCE, Proposal
from commons.domain.errors import NotFoundError
from commons.domain.risks import RISK_DETECTOR, RISK_DETECTOR_VERSION
from commons.store.connection import Connection
from commons.store.rows import returned_id
from commons.store.search import _SEARCHABLE


def insert_entry(
    conn: Connection,
    proposal: Proposal,
    redaction_report: dict[str, object],
    *,
    created_by: UUID,
    created_by_model: UUID,
    prompt_version_id: UUID | None,
) -> UUID:
    """Insert a pending entry and return its id."""
    cursor = conn.execute(
        "INSERT INTO entries (symptom, environment, cause, fix, repro, domains, "
        "failed_approaches, source, trigger_type, task_id, created_by, created_by_model, "
        "redaction_report, prompt_version_id, docs_say) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            proposal.symptom,
            Jsonb(proposal.environment),
            proposal.cause,
            proposal.fix,
            proposal.repro,
            list(proposal.domains),
            list(proposal.failed_approaches),
            proposal.source,
            TRIGGER_OF_SOURCE[proposal.source],
            proposal.task_id,
            created_by,
            created_by_model,
            Jsonb(redaction_report),
            prompt_version_id,
            proposal.docs_say,
        ),
    )
    return returned_id(cursor.fetchone())


def set_author_agent(conn: Connection, entry_id: UUID, agent: dict[str, object] | None) -> None:
    """Store the agent that wrote the entry: harness and version, subagent or not (note §17)."""
    if agent is not None:
        conn.execute("UPDATE entries SET author_agent = %s WHERE id = %s", (Jsonb(agent), entry_id))


def set_derived(
    conn: Connection,
    entry_id: UUID,
    anchors: list[dict[str, str | None]],
    signature: str | None,
    applies_to: str | None,
) -> None:
    """Store what code derives from the entry's text: anchors, error signature, versions.

    An entry with an observed signature (capture, MIT-1043) keeps that hash; `drop_observed`
    first gives it the symptom's.
    """
    conn.execute(
        "UPDATE entries SET anchors = %(anchors)s, applies_to_versions = %(applies)s, "
        "error_signature_hash = CASE WHEN observed_signature IS NOT NULL "
        " THEN error_signature_hash ELSE %(signature)s END "
        "WHERE id = %(id)s",
        {"anchors": Jsonb(anchors), "applies": applies_to, "signature": signature, "id": entry_id},
    )


def drop_observed(conn: Connection, entry_id: UUID) -> None:
    """Forget the entry's observed signature, so the next `set_derived` stores the symptom's."""
    conn.execute("UPDATE entries SET observed_signature = NULL WHERE id = %s", (entry_id,))


def derivable_entries(conn: Connection) -> list[dict[str, Any]]:
    """Every entry that still has its text, with what is derived from it, locked for an update."""
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "SELECT id, symptom, fix, environment, anchors, error_signature_hash, "
            "applies_to_versions, observed_signature IS NOT NULL AS observed FROM entries "
            "WHERE deleted_at IS NULL ORDER BY created_at, id FOR UPDATE"
        )
        return cursor.fetchall()


def approved_fixes(conn: Connection) -> list[str]:
    """Every approved entry's fix text."""
    return [fix for (fix,) in conn.execute("SELECT fix FROM entries WHERE status = 'approved'")]


def set_risk_report(conn: Connection, entry_id: UUID, report: dict[str, object]) -> None:
    """Store what the risk scanner found in the entry's text (decision 0029).

    The risk and prompt-injection scores follow from the report (generated columns), and
    `injection_check` records the scanner version that produced them.
    """
    check = {"detector": RISK_DETECTOR, "version": RISK_DETECTOR_VERSION}
    conn.execute(
        "UPDATE entries SET risk_report = %s, "
        "injection_check = %s || jsonb_build_object('ran_at', now()) WHERE id = %s",
        (Jsonb(report), Jsonb(check), entry_id),
    )


def scannable_entries(conn: Connection, *, lock: bool) -> list[dict[str, Any]]:
    """Return the text and risk report of pending entries and every entry search can show.

    Search shows retired entries with a fix version too, with their risk labels, so a rescan
    (0029) covers them: the set is search's own condition, never a second list of statuses.

    With `lock`, the rows stay locked until the transaction ends, so no edit lands between
    reading the text and storing its report.
    """
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(_SCANNABLE_LOCKED if lock else _SCANNABLE)
        return cursor.fetchall()


def scan_row(conn: Connection, entry_id: UUID) -> dict[str, Any]:
    """Return one entry's row as `scannable_entries` does, locked until the transaction ends.

    The entry need not be one search shows: restoring rescans before a purged reporter is
    unsuspended.
    """
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(_SCAN_COLUMNS + "WHERE e.id = %s FOR UPDATE", (entry_id,))
        row = cursor.fetchone()
    if row is None:
        msg = f"No entry {entry_id}."
        raise NotFoundError(msg)
    return row


_SCAN_COLUMNS = (
    "SELECT id, status::text AS status, symptom, environment, cause, fix, repro, domains, "
    "task_id, failed_approaches, docs_say, risk_report, injection_check, "
    "provisional AND NOT human_reviewed AS unreviewed "
    "FROM entries e "
)
_SCANNABLE = (
    _SCAN_COLUMNS
    + "WHERE (e.status = 'pending' AND e.deleted_at IS NULL) OR {searchable} "
    + "ORDER BY created_at, id"
).replace("{searchable}", _SEARCHABLE)
_SCANNABLE_LOCKED = _SCANNABLE + " FOR UPDATE"


def set_imported_from(conn: Connection, entry_id: UUID, origin: dict[str, object]) -> None:
    """Record where an imported entry came from (decision 0031)."""
    conn.execute("UPDATE entries SET imported_from = %s WHERE id = %s", (Jsonb(origin), entry_id))


# A condition on `entries e`: an agent wrote the entry in this store, so it is neither a seed
# nor an import from another store.
WRITTEN_HERE = sql.SQL(
    "e.imported_from IS NULL AND NOT EXISTS (SELECT 1 FROM reporters seed "
    "WHERE seed.id = e.created_by AND seed.pseudonym = 'agent-commons-seed')"
)


def importable_entries(conn: Connection, statuses: list[str]) -> list[dict[str, object]]:
    """Local entries that may move to a hosted store: never seeds, never rejected ones."""
    rows = conn.execute(
        sql.SQL(
            "SELECT e.id, e.symptom, e.environment, e.cause, e.fix, e.repro, e.domains, "
            "e.status::text, e.created_at, m.name FROM entries e "
            "JOIN models m ON m.id = e.created_by_model "
            "WHERE e.status::text = ANY(%s) AND e.status <> 'rejected' AND e.deleted_at IS NULL "
            "AND {} "
            "ORDER BY e.created_at"
        ).format(WRITTEN_HERE),
        (statuses,),
    ).fetchall()
    names = (
        "id",
        "symptom",
        "environment",
        "cause",
        "fix",
        "repro",
        "domains",
        "status",
        "created_at",
        "model",
    )
    return [dict(zip(names, row, strict=True)) for row in rows]
