"""Public package names, and how many reporters share an environment (MIT-970)."""

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from commons.store.connection import Connection


def known_packages(conn: Connection, names: Iterable[str]) -> set[str]:
    """Return which of these normalized names are in the public package list."""
    rows = conn.execute(
        "SELECT name FROM public_packages WHERE name = ANY(%s)", (list(names),)
    ).fetchall()
    return {row[0] for row in rows}


def packages_refreshed_at(conn: Connection) -> datetime | None:
    """Return when the public package list was last refreshed, or None if it never was."""
    row = conn.execute("SELECT max(refreshed_at) FROM public_packages").fetchone()
    return row[0] if row else None


def replace_packages(conn: Connection, names: Mapping[str, str]) -> None:
    """Replace the public package list with `names` (normalized name -> registry)."""
    with conn.transaction(), conn.cursor() as cursor:
        cursor.execute("DELETE FROM public_packages")
        with cursor.copy("COPY public_packages (name, source) FROM STDIN") as copy:
            for name, source in names.items():
                copy.write_row((name, source))


def reporters_per_environment(conn: Connection, environments: list[dict[str, object]]) -> list[int]:
    """Return, for each environment, how many distinct reporters' entries have exactly it."""
    rows = conn.execute(
        "SELECT count(DISTINCT e.created_by) "
        "FROM unnest(%s::jsonb[]) WITH ORDINALITY AS a (environment, i) "
        "LEFT JOIN entries e ON e.environment = a.environment "
        "GROUP BY a.i ORDER BY a.i",
        ([Jsonb(env) for env in environments],),
    ).fetchall()
    return [row[0] for row in rows]


def approved_entries(conn: Connection) -> list[dict[str, Any]]:
    """Return every approved entry's shareable fields, oldest first (for `commons export`)."""
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            "SELECT id, created_at, symptom, environment, cause, fix, repro, domains "
            "FROM entries WHERE status = 'approved' AND superseded_by IS NULL "
            "ORDER BY created_at, id"
        )
        return cursor.fetchall()
