from collections.abc import Callable, Sequence
from dataclasses import fields
from typing import Any
from uuid import UUID

from psycopg.rows import dict_row

from commons.domain.lifecycle import shown_despite_fix
from commons.domain.risks import risk_labels
from commons.domain.search import (
    GENERIC_WORDS,
    MIN_RELEVANCE,
    Lexemes,
    SearchHit,
    SearchRequest,
    query_coverage,
    relevance,
    version_factor,
)
from commons.store.connection import Connection
from commons.store.outcome_stats import OUTCOME_STATS, OUTCOME_STATS_PARAMS

CANDIDATES = 50

# What search can show: approved entries, and retired ones with a fix version (shown to callers
# before the fix, decision 0026), never deleted ones (MIT-968) or those of a suspended (purged)
# reporter (0029). Word
# rarity is counted over the same set, or a retired entry's own words would count as unknown
# and it could never match.
_SEARCHABLE = """(
    e.superseded_by IS NULL AND e.deleted_at IS NULL
    AND (e.status = 'approved' OR (e.status = 'retired' AND e.fixed_in IS NOT NULL))
    AND NOT EXISTS (
        SELECT 1 FROM reporters sr WHERE sr.id = e.created_by AND sr.suspended_at IS NOT NULL
    )
)"""

# What a hit is built from, for one entry `e` (see `_hit`).
_HIT_COLUMNS = """
    e.id AS entry_id, e.symptom, e.environment, e.cause, e.fix, e.repro,
    coalesce(s.score, 0.5) AS outcome_score,
    m.name AS proposed_by_model, e.human_reviewed,
    coalesce(o.used_outcomes, 0) AS used_outcomes, coalesce(o.successes, 0) AS successes,
    o.last_confirmed, e.revision, e.fixed_in, e.status::text AS status, e.risk_report,
    e.confirmed_at IS NOT NULL AS confirmed, e.imported_from, e.docs_say"""
_HIT_JOINS = """
JOIN models m ON m.id = e.created_by_model
LEFT JOIN LATERAL (
    SELECT score FROM ranking_snapshots WHERE entry_id = e.id ORDER BY computed_at DESC LIMIT 1
) s ON true
LEFT JOIN ({stats}) o ON o.entry_id = e.id
""".replace("{stats}", OUTCOME_STATS)

# The words relevance scores an entry by (decision 0025): its symptom, aliases and domains, and
# its cause and fix.
_TEXT_WORDS = """
    tsvector_to_array(to_tsvector('english', e.symptom || ' ' || array_to_string(e.aliases, ' ')
        || ' ' || array_to_string(e.domains, ' '))) AS symptom_words,
    tsvector_to_array(to_tsvector('english', e.cause || ' ' || e.fix)) AS body_words"""
# The caller's language, if it gave one, against the entry's.
_LANGUAGE = """(
      %(language)s::text IS NULL
      OR e.environment->>'language' IS NULL
      OR lower(split_part(e.environment->>'language', ' ', 1)) = %(language)s
  )"""

# Decision 0025, replacing 0012's ordering. Candidates share at least one stemmed word with
# the query (OR of plainto_tsquery lexemes); `relevance` then scores each by rarity-weighted
# coverage, drops those under MIN_RELEVANCE, and the score is relevance x version factor x the
# latest snapshot score (the outcome score, 0.5 prior).
_CANDIDATES = (
    """
WITH q AS (SELECT replace(plainto_tsquery('english', %(query)s)::text, '&', '|') AS text)
SELECT {columns},{words}
FROM q, entries e {joins}
WHERE q.text <> ''
  AND {searchable}
  AND e.search_vector @@ q.text::tsquery
  AND {language}
ORDER BY ts_rank_cd(e.search_vector, q.text::tsquery) DESC, e.created_at DESC
LIMIT %(candidates)s
""".replace("{columns}", _HIT_COLUMNS)
    .replace("{words}", _TEXT_WORDS)
    .replace("{joins}", _HIT_JOINS)
    .replace("{searchable}", _SEARCHABLE)
    .replace("{language}", _LANGUAGE)
)

_ENTRY_HITS = (
    "SELECT" + _HIT_COLUMNS + "\nFROM entries e" + _HIT_JOINS + "WHERE e.id = ANY(%(ids)s)"
)

# One entry by id, if search could show it: `commons_get` never reveals pending or deleted ones.
_SEARCHABLE_HIT = (_ENTRY_HITS + "\n  AND {searchable}").replace("{searchable}", _SEARCHABLE)

_QUERY_WORDS = """
SELECT tsvector_to_array(to_tsvector('english', %(query)s)),
       tsvector_to_array(to_tsvector('english', %(generic)s)),
       (SELECT count(*) FROM entries e WHERE {searchable})
""".replace("{searchable}", _SEARCHABLE)

# How many searchable entries contain each word.
_FREQUENCY = """
SELECT word, count(*) FROM entries e, unnest(tsvector_to_array(e.search_vector)) AS word
WHERE {searchable} AND word = ANY(%(words)s) GROUP BY word
""".replace("{searchable}", _SEARCHABLE)

_HIT_FIELDS = {f.name for f in fields(SearchHit)}


def find_entries(conn: Connection, request: SearchRequest) -> list[SearchHit]:
    """Return approved entries relevant to the request, best first."""
    words = _query_words(conn, request.query)
    if words is None:
        return []
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            _CANDIDATES,
            {
                "query": request.query,
                "language": request.language(),
                "candidates": CANDIDATES,
                **OUTCOME_STATS_PARAMS,
            },
        )
        candidates = cursor.fetchall()
    asked_libraries = (request.environment or {}).get("libraries")
    hits = []
    for candidate, fit in zip(candidates, _fits(conn, words, candidates), strict=True):
        retired = candidate["status"] == "retired"
        if retired and not shown_despite_fix(candidate["fixed_in"], asked_libraries):
            continue  # retired, and the caller is on a fixed version (decision 0026)
        if fit >= MIN_RELEVANCE:
            versions = version_factor(asked_libraries, candidate["environment"].get("libraries"))
            hits.append(_hit(candidate, relevance=fit, version_factor=versions))
    hits.sort(key=lambda hit: hit.score, reverse=True)
    return hits[: request.limit]


_QueryWords = tuple[frozenset[str], frozenset[str], int]  # the query's, the generic, entries


def _query_words(conn: Connection, query: str) -> _QueryWords | None:
    """Return the query's stemmed words, the generic ones and how many entries can show."""
    row = conn.execute(_QUERY_WORDS, {"query": query, "generic": GENERIC_WORDS}).fetchone()
    if row is None or not row[0]:
        return None
    return frozenset(row[0]), frozenset(row[1]), row[2]


def _fits(
    conn: Connection,
    words: _QueryWords,
    candidates: list[dict[str, Any]],
    score: Callable[[Lexemes], float] = relevance,
) -> list[float]:
    """Return each candidate's `score` for the query (`_TEXT_WORDS`), by word rarity."""
    query, generic, total = words
    every = set(query).union(*(c["symptom_words"] + c["body_words"] for c in candidates))
    frequency: dict[str, int] = dict(conn.execute(_FREQUENCY, {"words": list(every)}).fetchall())
    return [
        score(
            Lexemes(
                query=query,
                symptom=frozenset(c["symptom_words"]),
                body=frozenset(c["body_words"]),
                frequency=frequency,
                entries=total,
                generic=generic,
            )
        )
        for c in candidates
    ]


def entry_hits(conn: Connection, entry_ids: list[UUID]) -> dict[UUID, SearchHit]:
    """Return the hit `search` would show for each entry, as a full match on any version."""
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(_ENTRY_HITS, {"ids": entry_ids, **OUTCOME_STATS_PARAMS})
        rows = cursor.fetchall()
    return {row["entry_id"]: _hit(row, relevance=1.0, version_factor=1.0) for row in rows}


def searchable_hit(conn: Connection, entry_id: UUID) -> SearchHit | None:
    """Return the entry as a full match on any version, or None if search can't show it."""
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(_SEARCHABLE_HIT, {"ids": [entry_id], **OUTCOME_STATS_PARAMS})
        row = cursor.fetchone()
    return None if row is None else _hit(row, relevance=1.0, version_factor=1.0)


# Approved entries naming one of the libraries, best outcome score first (the SessionStart
# index, MIT-953). Only approved: an index never shows retired entries.
_LIBRARY_HITS = (
    """
SELECT {columns}
FROM entries e {joins}
WHERE {searchable} AND e.status = 'approved'
  AND EXISTS (
      SELECT 1 FROM jsonb_object_keys(CASE jsonb_typeof(e.environment->'libraries')
          WHEN 'object' THEN e.environment->'libraries' ELSE '{}' END) AS name
      WHERE lower(name) = ANY(%(names)s)
  )
ORDER BY coalesce(s.score, 0.5) DESC, e.created_at DESC
LIMIT %(candidates)s
""".replace("{columns}", _HIT_COLUMNS)
    .replace("{joins}", _HIT_JOINS)
    .replace("{searchable}", _SEARCHABLE)
)


def library_hits(conn: Connection, libraries: dict[str, object]) -> list[SearchHit]:
    """Return approved entries for any of these libraries, scored by version and outcome."""
    names = [name.lower() for name in libraries]
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            _LIBRARY_HITS, {"names": names, "candidates": CANDIDATES, **OUTCOME_STATS_PARAMS}
        )
        rows = cursor.fetchall()
    return _scored(rows, libraries)


# Approved entries tied to what an agent is about to do (MIT-952): an anchor naming one of the
# packages, files or commands, or a package among the entry's environment libraries.
_ANCHORED_HITS = (
    """
SELECT {columns}
FROM entries e {joins}
WHERE {searchable} AND e.status = 'approved'
  AND (
      EXISTS (
          SELECT 1 FROM jsonb_array_elements(e.anchors) AS a
          WHERE (a->>'kind' = 'package' AND a->>'value' = ANY(%(packages)s))
             OR (a->>'kind' = 'file' AND a->>'value' = ANY(%(files)s))
             OR (a->>'kind' = 'command' AND a->>'value' = ANY(%(commands)s))
      )
      OR EXISTS (
          SELECT 1 FROM jsonb_object_keys(CASE jsonb_typeof(e.environment->'libraries')
              WHEN 'object' THEN e.environment->'libraries' ELSE '{}' END) AS name
          WHERE lower(name) = ANY(%(packages)s)
      )
  )
ORDER BY coalesce(s.score, 0.5) DESC, e.created_at DESC
LIMIT %(candidates)s
""".replace("{columns}", _HIT_COLUMNS)
    .replace("{joins}", _HIT_JOINS)
    .replace("{searchable}", _SEARCHABLE)
)


def anchored_hits(
    conn: Connection,
    libraries: dict[str, object],
    *,
    packages: Sequence[str] = (),
    files: Sequence[str] = (),
    commands: Sequence[str] = (),
) -> list[SearchHit]:
    """Return approved entries anchored to any of these, scored by version and outcome.

    `packages` are lowercase names; `libraries` the caller's versions (requested or declared)
    for the version factor.
    """
    params = {
        "packages": list(packages),
        "files": list(files),
        "commands": list(commands),
        "candidates": CANDIDATES,
        **OUTCOME_STATS_PARAMS,
    }
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(_ANCHORED_HITS, params)
        rows = cursor.fetchall()
    return _scored(rows, libraries)


# Approved entries with this error signature (the failure paths' cue, MIT-1043), by the
# indexed column: a captured entry keeps the signature its recovery's hooks observed. Search's
# language filter applies, as it does to text candidates. A hash nothing verified (observed
# with no template, as a hosted client outside full_trace reports it) counts only once a
# human reviewed the entry; a symptom's own hash and a verified one are code's.
_SIGNATURE_HITS = (
    """
SELECT {columns}, {words}
FROM entries e {joins}
WHERE {searchable} AND e.status = 'approved' AND e.error_signature_hash = %(signature)s
  AND (e.human_reviewed OR e.observed_signature IS NULL
       OR coalesce(e.observed_signature->>'message_template', '') <> '')
  AND {language}
ORDER BY coalesce(s.score, 0.5) DESC, e.created_at DESC
LIMIT %(candidates)s
""".replace("{columns}", _HIT_COLUMNS)
    .replace("{words}", _TEXT_WORDS)
    .replace("{joins}", _HIT_JOINS)
    .replace("{searchable}", _SEARCHABLE)
    .replace("{language}", _LANGUAGE)
)


def signature_hits(conn: Connection, request: SearchRequest, signature: str) -> list[SearchHit]:
    """Return approved entries with this error signature, scored by version and outcome.

    Each is a full match, but only if it contains the request's words: its query coverage
    must clear search's floor (MIN_RELEVANCE), so the stored hash alone never makes an entry
    about an error. Coverage alone, since a hosted cue outside full_trace is only the error
    type, and any symptom says more than that.
    """
    words = _query_words(conn, request.query)
    if words is None:
        return []
    params = {
        "signature": signature,
        "language": request.language(),
        "candidates": CANDIDATES,
        **OUTCOME_STATS_PARAMS,
    }
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(_SIGNATURE_HITS, params)
        rows = cursor.fetchall()
    fits = _fits(conn, words, rows, query_coverage)
    kept = [row for row, fit in zip(rows, fits, strict=True) if fit >= MIN_RELEVANCE]
    libraries = (request.environment or {}).get("libraries")
    return _scored(kept, libraries if isinstance(libraries, dict) else {})


def _scored(rows: list[dict[str, Any]], libraries: dict[str, object]) -> list[SearchHit]:
    """Full matches, scored by the version factor against `libraries` and outcome, best first."""
    hits = [
        _hit(
            row,
            relevance=1.0,
            version_factor=version_factor(libraries, row["environment"].get("libraries")),
        )
        for row in rows
    ]
    return sorted(hits, key=lambda hit: hit.score, reverse=True)


def _hit(row: dict[str, Any], *, relevance: float, version_factor: float) -> SearchHit:
    """Build a hit from `_HIT_COLUMNS`. Only a retired entry shows its fix version (0026)."""
    values = {k: v for k, v in row.items() if k in _HIT_FIELDS}
    values["risks"] = tuple(risk_labels(row["risk_report"]))
    if row["status"] != "retired":
        values["fixed_in"] = None
    return SearchHit(**values, relevance=relevance, version_factor=version_factor)


# Approved and pending entries sharing a word with a proposal's symptom (decision 0027).
_SIMILAR = """
WITH q AS (SELECT replace(plainto_tsquery('english', %(query)s)::text, '&', '|') AS text)
SELECT e.id,
    tsvector_to_array(to_tsvector('english', e.symptom || ' ' || array_to_string(e.aliases, ' ')
        || ' ' || array_to_string(e.domains, ' '))) AS symptom_words,
    tsvector_to_array(to_tsvector('english', e.cause || ' ' || e.fix)) AS body_words
FROM q, entries e
WHERE q.text <> '' AND e.status IN ('approved', 'pending') AND e.superseded_by IS NULL
  AND e.deleted_at IS NULL
  AND e.id <> ALL(%(exclude)s) AND e.search_vector @@ q.text::tsquery
ORDER BY ts_rank_cd(e.search_vector, q.text::tsquery) DESC
LIMIT %(candidates)s
"""


# Word frequencies over everything duplicates are checked against: approved and pending.
_FREQUENCY_LIVE = """
SELECT word, count(*) FROM entries e, unnest(tsvector_to_array(e.search_vector)) AS word
WHERE e.status IN ('approved', 'pending') AND e.deleted_at IS NULL AND word = ANY(%(words)s)
GROUP BY word
"""
_LIVE = (
    "SELECT count(*) FROM entries WHERE status IN ('approved', 'pending') AND deleted_at IS NULL"
)


def similar_entries(
    conn: Connection, text: str, exclude: list[UUID], limit: int = 3
) -> list[tuple[UUID, float]]:
    """Return approved or pending entries most like `text`, with their relevance, best first."""
    row = conn.execute(_QUERY_WORDS, {"query": text, "generic": GENERIC_WORDS}).fetchone()
    if row is None or not row[0]:
        return []
    query, generic = frozenset(row[0]), frozenset(row[1])
    live = conn.execute(_LIVE).fetchone()
    total = live[0] if live else 0
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(_SIMILAR, {"query": text, "exclude": exclude, "candidates": CANDIDATES})
        candidates = cursor.fetchall()
    words = set(query).union(*(c["symptom_words"] + c["body_words"] for c in candidates))
    found = conn.execute(_FREQUENCY_LIVE, {"words": list(words)}).fetchall()
    frequency: dict[str, int] = dict(found)
    scored = [
        (
            candidate["id"],
            relevance(
                Lexemes(
                    query=query,
                    symptom=frozenset(candidate["symptom_words"]),
                    body=frozenset(candidate["body_words"]),
                    frequency=frequency,
                    entries=max(total, 1),
                    generic=generic,
                )
            ),
        )
        for candidate in candidates
    ]
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[:limit]
