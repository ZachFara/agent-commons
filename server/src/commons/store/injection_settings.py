"""A hosted store's own injection config (MIT-1039): the deployment's, and per reporter."""

from typing import Any
from uuid import UUID

from psycopg.types.json import Jsonb

from commons.store.connection import Connection


def injection_settings(conn: Connection, reporter_id: UUID | None) -> dict[str, Any]:
    """Return the `injection` object in force: the deployment's, the reporter's keys over it."""
    rows = conn.execute(
        "SELECT injection FROM injection_settings WHERE reporter_id IS NULL OR reporter_id = %s"
        " ORDER BY reporter_id NULLS FIRST",
        (reporter_id,),
    ).fetchall()
    merged: dict[str, Any] = {}
    for (injection,) in rows:
        merged.update(injection)
    return merged


def stored_injection(conn: Connection, reporter_id: UUID | None) -> dict[str, Any] | None:
    """Return the one row's `injection` object (the deployment's when None), if it is set."""
    row = conn.execute(
        "SELECT injection FROM injection_settings WHERE reporter_id IS NOT DISTINCT FROM %s",
        (reporter_id,),
    ).fetchone()
    return None if row is None else dict(row[0])


def set_injection(conn: Connection, reporter_id: UUID | None, injection: dict[str, Any]) -> None:
    """Store the deployment's (None) or a reporter's `injection` object, replacing any."""
    conn.execute(
        "INSERT INTO injection_settings (reporter_id, injection) VALUES (%s, %s)"
        " ON CONFLICT (reporter_id) DO UPDATE SET injection = EXCLUDED.injection",
        (reporter_id, Jsonb(injection)),
    )


def clear_injection(conn: Connection, reporter_id: UUID | None) -> None:
    """Remove the deployment's (None) or a reporter's `injection` object."""
    conn.execute(
        "DELETE FROM injection_settings WHERE reporter_id IS NOT DISTINCT FROM %s", (reporter_id,)
    )
