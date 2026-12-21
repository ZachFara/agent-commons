"""Recoveries and abandoned checks Stop detects from a task's events (MIT-945, MIT-964)."""

import hashlib
from collections.abc import Iterable
from uuid import UUID

from psycopg.types.json import Jsonb

from commons.domain.errors import InvalidInputError, NotFoundError
from commons.domain.recoveries import (
    Abandoned,
    CaptureConfig,
    CaptureStatus,
    CaptureWindow,
    Recovery,
    RecoveryCounts,
    TaskEvent,
    capture_record_hash,
)
from commons.store.connection import Connection
from commons.store.rows import returned_id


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


def record_capture_config(conn: Connection, task_id: UUID, record: dict[str, object]) -> None:
    """Record on the task the capture config its session ran under, and its hash (MIT-948)."""
    digest = capture_record_hash(record)
    conn.execute(
        "UPDATE tasks SET capture_config = %s, capture_config_hash = %s "
        "WHERE id = %s AND capture_config_hash IS DISTINCT FROM %s",
        (Jsonb(record), digest, task_id, digest),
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


_WINDOW = (
    "SELECT t.session_id, r.check_kind::text, r.attempts, r.first_failed_at, r.passed_at, "
    "(SELECT e.data->>'key' FROM task_events e WHERE e.task_id = r.task_id "
    " AND e.kind = 'command_run' AND e.created_at = r.passed_at LIMIT 1), "
    "ARRAY(SELECT DISTINCT concat_ws(': ', e.data->'error_signature'->>'error_type', "
    "  nullif(e.data->'error_signature'->>'message_template', '')) "
    " FROM task_events e WHERE e.task_id = r.task_id AND e.kind = 'test_run' "
    " AND e.data->'error_signature'->>'hash' = ANY(r.error_signature_hashes) ORDER BY 1), "
    "nullif(m.name, 'unknown') "
    "FROM recoveries r JOIN tasks t ON t.id = r.task_id LEFT JOIN models m ON m.id = t.model_id "
    "WHERE r.id = %s"
)


def capture_window(conn: Connection, recovery_id: UUID) -> CaptureWindow | None:
    """Return what the capture fork is told about a recovery, or None if there is none."""
    row = conn.execute(_WINDOW, (recovery_id,)).fetchone()
    if row is None:
        return None
    session_id, kind, attempts, first, passed, command, errors, model = row
    return CaptureWindow(session_id, kind, attempts, first, passed, command, tuple(errors), model)


def recovery_reporter(conn: Connection, recovery_id: UUID) -> UUID | None:
    """Return the reporter whose task a recovery belongs to, or None if there is none."""
    row = conn.execute(
        "SELECT t.reporter_id FROM recoveries r JOIN tasks t ON t.id = r.task_id WHERE r.id = %s",
        (recovery_id,),
    ).fetchone()
    return None if row is None else returned_id(row)


def claim_forks(conn: Connection, task_id: UUID, config: CaptureConfig) -> list[UUID]:
    """Mark the task's pending recoveries `forked`, as many as the day's budget has left.

    Only the main agent's recoveries with `min_attempts` or more: the fork resumes the main
    session, which sees a subagent's work only as its summary. Test traffic is never forked.
    The budget is the task's reporter's, so on a hosted store one user never spends another's.
    """
    rows = conn.execute(
        "WITH spent AS (SELECT count(*) AS n FROM recoveries r JOIN tasks t ON t.id = r.task_id "
        " WHERE r.capture_status IN ('forked', 'captured', 'declined', 'failed') "
        " AND r.updated_at > now() - interval '1 day' "
        " AND t.reporter_id = (SELECT reporter_id FROM tasks WHERE id = %(t)s)), "
        "picked AS (SELECT id FROM recoveries WHERE task_id = %(t)s "
        " AND capture_status = 'pending' AND NOT excluded AND NOT subagent "
        " AND attempts >= %(min)s ORDER BY passed_at DESC "
        " LIMIT greatest(%(max)s - (SELECT n FROM spent), 0) FOR UPDATE SKIP LOCKED) "
        "UPDATE recoveries SET capture_status = 'forked' WHERE id IN (SELECT id FROM picked) "
        "RETURNING id",
        {"t": task_id, "min": config.min_attempts, "max": config.max_forks_per_day},
    ).fetchall()
    return [found for (found,) in rows]


def start_capture(
    conn: Connection, recovery_id: UUID, prompt_version_id: UUID | None, capture_task: UUID | None
) -> bool:
    """Record that a fork was sent the capture prompt of this version, under `capture_task`.

    Only a recovery waiting for a fork (`pending`, or `forked` by a claim) starts one; one
    that was captured, declined or failed never restarts. The first task named is kept: only
    entries proposed under it, from then on, can take the recovery's signature (MIT-1043).
    """
    started = conn.execute(
        "UPDATE recoveries SET capture_status = 'forked', capture_prompt_version_id = %(v)s, "
        "capture_started_at = CASE WHEN capture_task_id IS NULL AND %(t)s::uuid IS NOT NULL "
        " THEN now() ELSE capture_started_at END, "
        "capture_task_id = coalesce(capture_task_id, %(t)s) "
        "WHERE id = %(r)s AND capture_status IN ('pending', 'forked') RETURNING id",
        {"v": prompt_version_id, "t": capture_task, "r": recovery_id},
    ).fetchone()
    return started is not None


# Whether the observed signature `o.sig` (a test_run event's) fits the entry `e` (MIT-1043).
# A hosted client reports the hash, and the failure pushes take it as a full match, so it is
# taken only if the entry is about that error: its type appears in the symptom as a whole
# token (`Error` is not in `TypeError`; only names, codes and labels such as `go test`, never
# a bare `.` or space, count) and, when the
# event kept a message template (local and full_trace), every word of the template is a word
# of the symptom and the hash is the one those fields give (privacy/error_signatures.py).
# With no template (hosted outside full_trace) the hash can't be checked; it is still stored,
# the only key that mode has, and pushes only once a human reviewed the entry (store/search.py).
# The key is written only while the fork is live and no human has reviewed the entry: the
# recovery is `forked`, the entry was proposed under the task its fork started with, after
# that start, and it is pending or provisionally approved (a trusted contributor's, still
# in the review queue's sample) and not human-reviewed. A reviewed entry never changes key.
_CONSISTENT = """(
    coalesce(o.sig->>'error_type', '') <> ''
    AND o.sig->>'error_type'
        ~ '^[A-Za-z_]([A-Za-z0-9_.]*[A-Za-z0-9_])?( [A-Za-z0-9_.]*[A-Za-z0-9_])*$'
    AND e.symptom ~ ('(^|[^[:alnum:]_])' || replace(o.sig->>'error_type', '.', '\\.')
        || '($|[^[:alnum:]_])')
    AND (coalesce(o.sig->>'message_template', '') = '' OR (
        tsvector_to_array(to_tsvector('english',
            regexp_replace(o.sig->>'message_template', '<\\w+>', ' ', 'g')))
          <@ tsvector_to_array(to_tsvector('english', e.symptom))
        AND left(encode(sha256(convert_to(concat_ws(E'\\n', o.sig->>'error_type',
            o.sig->>'message_template', coalesce(o.sig->>'library', '')), 'UTF8')), 'hex'), 16)
          = o.sig->>'hash'
    ))
)"""

_REKEY = (
    "({consistent} AND NOT e.human_reviewed "
    "AND (e.status = 'pending' OR (e.status = 'approved' AND e.provisional)) "
    "AND r.capture_task_id = %(t)s AND e.created_at >= r.capture_started_at)"
).replace("{consistent}", _CONSISTENT)


def finish_capture(
    conn: Connection,
    recovery_id: UUID,
    capture_task_id: UUID,
    cost: dict[str, object],
    *,
    failed: bool,
) -> CaptureStatus:
    """Record a fork's outcome from what it proposed under `capture_task_id`.

    Entries it proposed are marked `fork`, with its cost, the recovery's difficulty, its
    task's capture config (MIT-948), the passing check as their verification, a main
    session (not a subagent) as their author and the error signature of the check's last
    failure as their own (the failure pushes look entries up by it), and the first is
    linked: `captured`.
    Otherwise `failed` if the fork errored, else `declined`.
    """
    row = conn.execute(
        "WITH proposed AS (UPDATE entries e SET trigger_type = 'fork', capture_cost = %(cost)s, "
        " attempts = r.attempts, command_length = r.command_length, "
        " time_to_fix_seconds = extract(epoch FROM r.passed_at - r.first_failed_at)::int, "
        " capture_config = t.capture_config, capture_config_hash = t.capture_config_hash, "
        # the passing run's command key, as `_WINDOW` reads it
        " verification = concat_ws(': ', r.check_kind::text, (SELECT p.data->>'key' "
        "  FROM task_events p WHERE p.task_id = r.task_id AND p.kind = 'command_run' "
        "  AND p.created_at = r.passed_at LIMIT 1)), "
        " author_agent = coalesce(e.author_agent, '{}') || '{\"subagent\": false}', "
        # the error the hooks saw on the check's last failure, if the entry is about it
        " error_signature_hash = CASE WHEN {rekey} THEN o.sig->>'hash' "
        "  ELSE e.error_signature_hash END, "
        " observed_signature = CASE WHEN {rekey} THEN jsonb_build_object("
        "  'error_type', o.sig->>'error_type', "
        "  'message_template', coalesce(o.sig->>'message_template', '')) "
        "  ELSE e.observed_signature END "
        " FROM recoveries r JOIN tasks t ON t.id = r.task_id "
        " LEFT JOIN LATERAL (SELECT f.data->'error_signature' AS sig FROM task_events f "
        "  WHERE f.task_id = r.task_id AND f.kind = 'test_run' AND f.created_at <= r.passed_at "
        "  AND f.data->'error_signature'->>'hash' = ANY(r.error_signature_hashes) "
        "  ORDER BY f.created_at DESC LIMIT 1) o ON true "
        " WHERE r.id = %(r)s AND r.capture_status = 'forked' "
        " AND e.task_id = %(t)s AND e.created_by = t.reporter_id "
        " RETURNING e.id, e.created_at) "
        "UPDATE recoveries SET capture_cost = %(cost)s, "
        " captured_entry_id = (SELECT id FROM proposed ORDER BY created_at, id LIMIT 1), "
        " capture_status = CASE WHEN EXISTS (SELECT 1 FROM proposed) THEN 'captured' "
        "  WHEN %(failed)s THEN 'failed' ELSE 'declined' END::capture_status "
        "WHERE id = %(r)s AND capture_status = 'forked' RETURNING capture_status::text".replace(
            "{rekey}", _REKEY
        ),
        {"r": recovery_id, "t": capture_task_id, "cost": Jsonb(cost), "failed": failed},
    ).fetchone()
    if row is None:
        exists = conn.execute("SELECT 1 FROM recoveries WHERE id = %s", (recovery_id,)).fetchone()
        if exists is None:
            msg = f"No recovery {recovery_id}."
            raise NotFoundError(msg)
        msg = f"Recovery {recovery_id} has no fork running: it was never started or has finished."
        raise InvalidInputError(msg)
    status: CaptureStatus = row[0]
    return status
