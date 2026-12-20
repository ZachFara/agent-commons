"""Public package names, and how many reporters share an environment (MIT-970)."""

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from commons.store.connection import Connection
from commons.store.search import _SEARCHABLE


def known_packages(conn: Connection, names: Iterable[str]) -> set[str]:
    """Return which of these normalized names are in the public package list."""
    rows = conn.execute(
        "SELECT name FROM public_packages WHERE name = ANY(%s)", (list(names),)
    ).fetchall()
    return {row[0] for row in rows}


def public_package_names(conn: Connection) -> list[str]:
    """Return the whole public package list, for hooks to filter what they send (MIT-994)."""
    return [row[0] for row in conn.execute("SELECT name FROM public_packages ORDER BY name")]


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


# Only approved, live entries count, and only from reporters with a track record: not
# suspended, holding a key that isn't a test key, and older than `min_age` (decision
# 2026-12-20-MIT-984), so throwaway keys and junk proposals can't reach k.
_TRUSTED_REPORTERS = """
SELECT count(DISTINCT r.id)
FROM unnest(%(environments)s::jsonb[]) WITH ORDINALITY AS a (environment, i)
LEFT JOIN entries e ON e.environment = a.environment
    AND e.status = 'approved' AND e.superseded_by IS NULL AND e.deleted_at IS NULL
LEFT JOIN reporters r ON r.id = e.created_by
    AND r.suspended_at IS NULL AND r.created_at <= now() - %(min_age)s
    AND EXISTS (SELECT 1 FROM api_keys k WHERE k.reporter_id = r.id AND NOT k.test)
GROUP BY a.i ORDER BY a.i
"""


def reporters_per_environment(
    conn: Connection, environments: list[dict[str, object]], min_age: timedelta
) -> list[int]:
    """Return, for each environment, how many trusted reporters' live entries have exactly it."""
    rows = conn.execute(
        _TRUSTED_REPORTERS,
        {"environments": [Jsonb(env) for env in environments], "min_age": min_age},
    ).fetchall()
    return [row[0] for row in rows]


# What `commons export` shares: approved entries search can show, so never deleted ones or a
# suspended reporter's (MIT-989).
_EXPORTABLE = """
SELECT e.id, e.created_at, e.symptom, e.environment, e.cause, e.fix, e.repro, e.domains
FROM entries e WHERE e.status = 'approved' AND {searchable}
ORDER BY e.created_at, e.id
""".replace("{searchable}", _SEARCHABLE)


def approved_entries(conn: Connection) -> list[dict[str, Any]]:
    """Return every approved entry's shareable fields, oldest first (for `commons export`)."""
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(_EXPORTABLE)
        return cursor.fetchall()
