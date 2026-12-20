from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from commons.domain.anchors import Anchor
from commons.domain.observations import TaskEventKind
from commons.domain.outcomes import ObservedRun
from commons.store.connection import Connection
from commons.store.rows import returned_id


def task_for_session(conn: Connection, session_id: str, reporter_id: UUID) -> UUID | None:
    """Return this reporter's task for the session, if SessionStart created one."""
    row = conn.execute(
        "SELECT id FROM tasks WHERE session_id = %s AND reporter_id = %s",
        (session_id, reporter_id),
    ).fetchone()
    return None if row is None else returned_id(row)


def add_task_event(
    conn: Connection, task_id: UUID, kind: TaskEventKind, data: dict[str, object]
) -> None:
    """Record a derived observation for the task."""
    conn.execute(
        "INSERT INTO task_events (task_id, kind, data) VALUES (%s, %s, %s)",
        (task_id, kind, Jsonb(data)),
    )


def test_runs(conn: Connection, task_id: UUID) -> list[ObservedRun]:
    """The task's test runs, oldest first."""
    rows = conn.execute(
        "SELECT data->>'command', (data->>'exit_code')::int, created_at, "
        "(data->>'at')::timestamptz, data->'failed_tests', data->'passed_tests' FROM task_events "
        "WHERE task_id = %s AND kind = 'test_run' ORDER BY created_at",
        (task_id,),
    ).fetchall()
    return [
        ObservedRun(
            command=command,
            exit_code=code,
            at=at,
            client_at=client_at,
            failed_tests=frozenset(failed or ()),
            passed_tests=frozenset(passed or ()),
        )
        for command, code, at, client_at, failed, passed in rows
    ]


@dataclass(frozen=True)
class TaskRetrieval:
    """The first retrieval of an entry in a task, with what Stop needs to judge it."""

    retrieval_id: UUID
    entry_id: UUID
    fix: str
    retrieved_at: datetime
    reported: bool
    quoted_change: str | None = None  # the agent's claim to check (model E)
    injected: bool = True  # false when the holdout withheld it: the agent never saw it
    holdout_rate: float | None = None  # the holdout drew it at this rate; None if no draw
    # only the SessionStart index or the Stop pointer named it: the agent never saw the entry
    pointer_only: bool = False
    anchors: list[Anchor] = field(default_factory=list)  # what the fix points to (model A)
    # the entry's first retrieval actually shown (injected, not a pointer); the event rule
    # judges from it (model A). None: never shown
    shown_at: datetime | None = None


def task_retrievals(conn: Connection, task_id: UUID) -> list[TaskRetrieval]:
    """Each entry the task's reporter retrieved in this task, at its earliest retrieval.

    An entry the holdout withheld and that was later shown (by `search`, say) has both: the
    held-out row is its counterfactual arm and the shown one is the retrieval it is credited on.
    """
    with conn.cursor(row_factory=class_row(TaskRetrieval)) as cursor:
        cursor.execute(
            "SELECT DISTINCT ON (r.entry_id, r.injected) r.id AS retrieval_id, r.entry_id, e.fix, "
            "r.created_at AS retrieved_at, (o.agent_assessment IS NOT NULL) AS reported, "
            "o.evidence->'applied'->>'quoted_change' AS quoted_change, r.injected, "
            "r.holdout_rate, "
            "bool_and(r.path IN ('session_index', 'stop')) OVER (PARTITION BY r.entry_id) "
            "AS pointer_only, e.anchors, min(r.created_at) FILTER (WHERE r.injected "
            "AND r.path NOT IN ('session_index', 'stop')) OVER (PARTITION BY r.entry_id) "
            "AS shown_at "
            "FROM retrievals r JOIN tasks t ON t.id = r.task_id AND t.reporter_id = r.reporter_id "
            "JOIN entries e ON e.id = r.entry_id "
            "LEFT JOIN outcomes o ON o.retrieval_id = r.id "
            "WHERE r.task_id = %s ORDER BY r.entry_id, r.injected, r.created_at, r.rank_position",
            (task_id,),
        )
        return cursor.fetchall()


def set_task_model(conn: Connection, task_id: UUID, model_id: UUID) -> None:
    """Record the observed model; it replaces self-reported ones in this task (decision 0009)."""
    conn.execute("UPDATE tasks SET model_id = %s WHERE id = %s", (model_id, task_id))
    conn.execute(
        "UPDATE retrievals SET model_id = %s WHERE task_id = %s AND model_id <> %s",
        (model_id, task_id, model_id),
    )
    conn.execute(
        "UPDATE entries e SET created_by_model = %s FROM tasks t "
        "WHERE t.id = %s AND e.task_id = t.id AND e.created_by = t.reporter_id "
        "AND e.created_by_model <> %s",
        (model_id, task_id, model_id),
    )


def end_turn(conn: Connection, task_id: UUID) -> datetime | None:
    """Record that a turn just ended; return when the previous one did (None: the first)."""
    row = conn.execute(
        "UPDATE tasks t SET last_stop_at = clock_timestamp() FROM (SELECT last_stop_at FROM tasks "
        "WHERE id = %s FOR UPDATE) old WHERE t.id = %s RETURNING old.last_stop_at",
        (task_id, task_id),
    ).fetchone()
    return None if row is None else row[0]


def acted_in_turn(conn: Connection, task_id: UUID, since: datetime | None) -> bool:
    """Whether the task searched or proposed since `since` (or ever, if None)."""
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM searches WHERE task_id = %(t)s "
        "  AND (%(since)s::timestamptz IS NULL OR created_at > %(since)s)) "
        "OR EXISTS (SELECT 1 FROM entries WHERE task_id = %(t)s "
        "  AND (%(since)s::timestamptz IS NULL OR created_at > %(since)s))",
        {"t": task_id, "since": since},
    ).fetchone()
    return bool(row and row[0])


def last_command_run(conn: Connection, task_id: UUID, key: str) -> UUID | None:
    """Return the task's latest command_run event for this command key, if any."""
    row = conn.execute(
        "SELECT id FROM task_events WHERE task_id = %s AND kind = 'command_run' "
        "AND data->>'key' = %s ORDER BY created_at DESC LIMIT 1",
        (task_id, key),
    ).fetchone()
    return None if row is None else returned_id(row)


@dataclass(frozen=True)
class FailingCheck:
    """A command whose latest run in the task failed, with that run's error signature."""

    key: str
    signature: dict[str, object]


def still_failing(conn: Connection, task_id: UUID) -> FailingCheck | None:
    """Return the check that failed most recently and has not passed since, with its signature.

    None unless that run has an error signature (MIT-943 puts one on failed command runs).
    """
    rows = conn.execute(
        "SELECT DISTINCT ON (data->>'key') data->>'key', (data->>'exit_code')::int, "
        "data->'error_signature', created_at FROM task_events "
        "WHERE task_id = %s AND kind = 'command_run' ORDER BY data->>'key', created_at DESC",
        (task_id,),
    ).fetchall()
    failing = [row for row in rows if row[1] not in {0, None} and isinstance(row[2], dict)]
    if not failing:
        return None
    key, _, signature, _ = max(failing, key=lambda row: row[3])
    return FailingCheck(key, signature)
