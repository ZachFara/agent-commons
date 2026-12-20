"""Recoveries and abandoned checks Stop detects from a task's events (MIT-945, MIT-964)."""

import hashlib
from collections.abc import Iterable
from uuid import UUID

from commons.domain.recoveries import (
    Abandoned,
    CaptureStatus,
    Recovery,
    RecoveryCounts,
    TaskEvent,
)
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
            "command_length, flaky, searched, subagent, capture_status, excluded) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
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
            ),
        )


def save_abandoned(
    conn: Connection, task_id: UUID, abandoned: list[Abandoned], *, excluded: bool
) -> None:
    """Make the task's abandoned checks exactly `abandoned` (Stop re-derives them every turn).

    A row whose check has since passed is deleted; a kept row keeps its `excluded`, which a
    correction may have set.
    """
    conn.execute(
        "DELETE FROM abandoned_checks a WHERE a.task_id = %s AND NOT EXISTS ("
        "SELECT 1 FROM unnest(%s::text[], %s::timestamptz[]) AS n (signature, first_failed_at) "
        "WHERE n.signature = a.error_signature_hash AND n.first_failed_at = a.first_failed_at)",
        (
            task_id,
            [item.error_signature for item in abandoned],
            [item.first_failed_at for item in abandoned],
        ),
    )
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO abandoned_checks (task_id, error_signature_hash, attempts, "
            "first_failed_at, last_failed_at, subagent, excluded) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (task_id, error_signature_hash, first_failed_at) DO UPDATE "
            "SET attempts = excluded.attempts, last_failed_at = excluded.last_failed_at",
            [
                (
                    task_id,
                    item.error_signature,
                    item.attempts,
                    item.first_failed_at,
                    item.last_failed_at,
                    item.subagent,
                    excluded,
                )
                for item in abandoned
            ],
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
