"""Recoveries Stop detects from a task's events (MIT-945, migration 0025)."""

import hashlib
from collections.abc import Iterable
from uuid import UUID

from commons.domain.recoveries import CaptureStatus, Recovery, RecoveryCounts, TaskEvent
from commons.store.connection import Connection


def task_history(conn: Connection, task_id: UUID) -> list[TaskEvent]:
    """Return the task's events and its Commons searches (kind `search`), oldest first."""
    rows = conn.execute(
        "SELECT kind::text, created_at, data FROM task_events WHERE task_id = %(t)s "
        "UNION ALL SELECT 'search', created_at, '{}'::jsonb FROM counted_searches "
        "WHERE task_id = %(t)s "
        "ORDER BY 2",
        {"t": task_id},
    ).fetchall()
    return [TaskEvent(kind, at, data) for kind, at, data in rows]


def save_recoveries(
    conn: Connection, task_id: UUID, recoveries: Iterable[Recovery], *, excluded: bool
) -> None:
    """Store each recovery the task has not stored yet; a flaky check's capture is skipped."""
    for found in recoveries:
        status: CaptureStatus = "skipped" if found.flaky else "pending"
        check = hashlib.sha256(f"{found.matched_by}:{found.check_key}".encode()).hexdigest()
        conn.execute(
            "INSERT INTO recoveries (task_id, check_kind, check_key_hash, matched_by, attempts, "
            "first_failed_at, passed_at, error_signature_hashes, file_path_hashes, "
            "command_length, flaky, searched, subagent, capture_status, excluded, "
            "matcher_version) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (task_id, check_key_hash, passed_at) DO NOTHING",
            (
                task_id,
                found.check_kind,
                check,
                found.matched_by,
                found.attempts,
                found.first_failed_at,
                found.passed_at,
                sorted(found.error_signatures),
                sorted(found.files),
                found.command_length,
                found.flaky,
                found.searched,
                found.subagent,
                status,
                excluded,
                found.matcher_version,
            ),
        )


def recovery_counts(conn: Connection, days: int) -> RecoveryCounts:
    """Recoveries and flaky checks that passed in the last `days` days."""
    row = conn.execute(
        "SELECT count(*) FILTER (WHERE NOT flaky), count(*) FILTER (WHERE flaky), "
        "count(*) FILTER (WHERE NOT flaky AND searched) FROM counted_recoveries "
        "WHERE passed_at > now() - make_interval(days => %s)",
        (days,),
    ).fetchone()
    return RecoveryCounts(*row) if row else RecoveryCounts(0, 0, 0)
