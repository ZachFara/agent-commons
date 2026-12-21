from uuid import UUID

from commons.store.connection import Connection
from commons.store.rows import returned_id


def start_task(
    conn: Connection,
    session_id: str,
    reporter_id: UUID,
    model_id: UUID | None,
    hook_prompt_version_id: UUID | None = None,
) -> UUID | None:
    """Return the session's task id, creating the task with the reporter's privacy default.

    A resumed session keeps its task; a newly observed model or hook version replaces the
    old one. Returns None if the session id already belongs to another reporter.
    """
    cursor = conn.execute(
        "INSERT INTO tasks (session_id, reporter_id, model_id, privacy_mode, "
        "hook_prompt_version_id) "
        "SELECT %s, id, %s, privacy_default, %s FROM reporters WHERE id = %s "
        "ON CONFLICT (session_id) DO UPDATE "
        "SET model_id = coalesce(EXCLUDED.model_id, tasks.model_id), "
        "hook_prompt_version_id = "
        "coalesce(EXCLUDED.hook_prompt_version_id, tasks.hook_prompt_version_id) "
        "WHERE tasks.reporter_id = EXCLUDED.reporter_id RETURNING id",
        (session_id, model_id, hook_prompt_version_id, reporter_id),
    )
    row = cursor.fetchone()
    return None if row is None else returned_id(row)


def latest_task(conn: Connection, reporter_id: UUID) -> UUID | None:
    """Return the reporter's most recently started or resumed task of the last day, if any.

    shortcut: two sessions open at once share the newer one's task; a session id from the MCP
    client would tell them apart, when Claude Code sends one.
    """
    row = conn.execute(
        "SELECT id FROM tasks WHERE reporter_id = %s AND updated_at > now() - interval '1 day' "
        "ORDER BY updated_at DESC LIMIT 1",
        (reporter_id,),
    ).fetchone()
    return None if row is None else returned_id(row)


def drop_to_entry(conn: Connection, task_id: UUID) -> None:
    """Record a full_trace task as entry mode from now on; any other mode stays (MIT-1026)."""
    conn.execute(
        "UPDATE tasks SET privacy_mode = 'entry' WHERE id = %s AND privacy_mode = 'full_trace'",
        (task_id,),
    )
