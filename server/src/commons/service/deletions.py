"""Deletion (decision 2026-12-19-MIT-968-deletion): erase entries, and re-apply erasures.

Contributors erase their own entries, admins a reporter's (a company's), and a restored backup
re-applies every logged deletion.

Erasing empties every text field of the entry, its revisions, reviewers' notes and traces, and
takes it out of search, the review queue, ranking and the contributor's trust record. The row,
its retrievals and outcomes stay without text, so aggregate figures still add up.
"""

from uuid import UUID

from commons.domain.errors import NotFoundError
from commons.service.identity import current_pseudonym, current_reporter
from commons.service.trust import update_trust_levels
from commons.store import deletions as store
from commons.store.connection import Connection
from commons.store.reporters import find_reporter


def delete_mine(conn: Connection, entry_id: UUID | None) -> int:
    """Erase one of the caller's entries, or all of them when `entry_id` is None."""
    ids = store.live_entries_of(conn, current_reporter(conn), entry_id)
    if entry_id is not None and not ids:
        msg = f"You have no entry {entry_id} to delete."
        raise NotFoundError(msg)
    return _erase(conn, ids, current_pseudonym(conn))


def delete_reporter(conn: Connection, pseudonym: str) -> int:
    """Erase every entry the reporter proposed (an admin, for a company that asks)."""
    reporter = find_reporter(conn, pseudonym)
    if reporter is None:
        msg = f"No reporter {pseudonym!r}."
        raise NotFoundError(msg)
    return _erase(conn, store.live_entries_of(conn, reporter, None), current_pseudonym(conn))


def replay(target: Connection, source: Connection) -> int:
    """Re-apply `source`'s deletion log to `target` (a restored backup); return entries erased."""
    log = store.deletion_log(source)
    with target.transaction():
        store.copy_log(target, log)
        ids = store.not_yet_erased(target, [i for (_, _, _, entry_ids) in log for i in entry_ids])
        if ids:
            store.erase(target, ids)
            update_trust_levels(target)
    return len(ids)


def _erase(conn: Connection, ids: list[UUID], by: str) -> int:
    if not ids:
        return 0
    with conn.transaction():
        store.erase(conn, ids)
        store.log_deletion(conn, ids, by)
        update_trust_levels(conn)  # their approved entries no longer count toward trust
    return len(ids)
