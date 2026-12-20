"""The trend inputs behind decay and absorption flags (MIT-965). Approved, unsuperseded entries."""

from collections import defaultdict
from datetime import datetime
from uuid import UUID

from psycopg import sql

from commons.domain.decay import ModelUse, VersionOutcome
from commons.domain.outcomes import SUCCESS_OUTCOMES
from commons.store.connection import Connection
from commons.store.insights import _RETRIEVALS_OF_SEARCH

_LIVE = "e.status = 'approved' AND e.superseded_by IS NULL"
_WINDOW = "created_at > now() - make_interval(weeks => %(weeks)s)"
# Week 0 is the oldest of the window, weeks - 1 the current one (rows stamped after the
# transaction began count as current).
_WEEK = "%(weeks)s - 1 - greatest(floor(extract(epoch FROM now() - created_at) / 604800), 0)::int"

_LIVE_ENTRIES = "SELECT e.id, e.symptom FROM entries e WHERE {live}".replace("{live}", _LIVE)

_ENTRY_WEEKS = """
SELECT entry_id, {week}, count(*) FROM counted_retrievals WHERE {window} GROUP BY 1, 2
""".replace("{week}", _WEEK).replace("{window}", _WINDOW)

_SEARCH_WEEKS = """
SELECT {week}, count(*) FROM counted_searches WHERE {window} GROUP BY 1
""".replace("{week}", _WEEK).replace("{window}", _WINDOW)

# Every model that searched or retrieved in the window; first seen is when its row was made.
_MODEL_SEARCHES = """
SELECT m.id, trim(m.name || ' ' || m.version), m.created_at,
       (SELECT count(*) FROM counted_searches s WHERE s.model_id = m.id AND s.{window})
FROM models m
""".replace("{window}", _WINDOW)

_MODEL_HITS = """
SELECT entry_id, model_id, count(*) FROM counted_retrievals WHERE {window} GROUP BY 1, 2
""".replace("{window}", _WINDOW)

_SNAPSHOTS = """
SELECT entry_id, used_rate, success_rate FROM ranking_snapshots
WHERE computed_at > now() - make_interval(weeks => %(weeks)s) ORDER BY entry_id, computed_at
"""

_DORMANT = """
SELECT e.id, (SELECT max(r.created_at) FROM counted_retrievals r WHERE r.entry_id = e.id)
FROM entries e
WHERE {live} AND e.created_at < now() - make_interval(days => %(days)s)
  AND NOT EXISTS (SELECT 1 FROM counted_retrievals r WHERE r.entry_id = e.id
                  AND r.created_at > now() - make_interval(days => %(days)s))
""".replace("{live}", _LIVE)

# The asker's libraries come from the search, kept only in full_trace mode (decision 0024).
_VERSION_OUTCOMES = sql.SQL("""
SELECT r.entry_id, e.environment->'libraries', s.environment->'libraries',
       o.outcome = ANY(%(success)s::outcome_kind[])
FROM counted_outcomes o JOIN counted_retrievals r ON r.id = o.retrieval_id
JOIN entries e ON e.id = r.entry_id
JOIN counted_searches s ON {linked}
WHERE {live} AND o.used IN ('yes', 'partial') AND o.outcome NOT IN ('unknown', 'abandoned')
""").format(linked=_RETRIEVALS_OF_SEARCH, live=sql.SQL(_LIVE))


def live_entries(conn: Connection) -> dict[UUID, str]:
    """Symptom of every approved entry nothing supersedes."""
    return dict(conn.execute(_LIVE_ENTRIES).fetchall())


def weekly_retrievals(conn: Connection, weeks: int) -> tuple[dict[UUID, list[int]], list[int]]:
    """Count retrievals per entry, and all searches, per week of the window, oldest first."""
    params = {"weeks": weeks}
    per_entry: dict[UUID, list[int]] = defaultdict(lambda: [0] * weeks)
    for entry_id, week, count in conn.execute(_ENTRY_WEEKS, params).fetchall():
        per_entry[entry_id][week] = count
    searches = [0] * weeks
    for week, count in conn.execute(_SEARCH_WEEKS, params).fetchall():
        searches[week] = count
    return dict(per_entry), searches


def model_uses(conn: Connection, weeks: int) -> dict[UUID, list[ModelUse]]:
    """Per entry retrieved in the window: every model's searches and its retrievals of it."""
    params = {"weeks": weeks}
    models = {row[0]: row[1:] for row in conn.execute(_MODEL_SEARCHES, params).fetchall()}
    hits: dict[UUID, dict[UUID, int]] = defaultdict(dict)
    for entry_id, model, count in conn.execute(_MODEL_HITS, params).fetchall():
        hits[entry_id][model] = count
    return {
        entry_id: [
            ModelUse(model=label, first_seen=seen, searches=searches, retrievals=by_model.get(m, 0))
            for m, (label, seen, searches) in models.items()
            if searches or m in by_model
        ]
        for entry_id, by_model in hits.items()
    }


def version_outcomes(conn: Connection) -> dict[UUID, list[VersionOutcome]]:
    """Per entry: used outcomes with a known result, by the asker's version of its libraries."""
    found: dict[UUID, list[VersionOutcome]] = defaultdict(list)
    rows = conn.execute(_VERSION_OUTCOMES, {"success": list(SUCCESS_OUTCOMES)}).fetchall()
    for entry_id, entry_libraries, asked, success in rows:
        if not isinstance(entry_libraries, dict) or not isinstance(asked, dict):
            continue
        names = {name.lower() for name in entry_libraries}
        found[entry_id] += [
            VersionOutcome(library=name, version=version, success=bool(success))
            for name, version in asked.items()
            if name.lower() in names and isinstance(version, str)
        ]
    return dict(found)


def snapshot_series(
    conn: Connection, weeks: int
) -> dict[UUID, list[tuple[float | None, float | None]]]:
    """(used_rate, success_rate) per entry from the window's ranking snapshots, oldest first."""
    series: dict[UUID, list[tuple[float | None, float | None]]] = defaultdict(list)
    for entry_id, used, success in conn.execute(_SNAPSHOTS, {"weeks": weeks}).fetchall():
        series[entry_id].append((used, success))
    return dict(series)


def dormant_entries(conn: Connection, days: int) -> dict[UUID, datetime | None]:
    """Live entries older than `days` and not retrieved in them, with their last retrieval."""
    return dict(conn.execute(_DORMANT, {"days": days}).fetchall())
