from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from psycopg.types.json import Jsonb

from commons.domain.injection import PUSH_PATHS, PullPath, PushPath
from commons.domain.search import SearchHit, SearchRequest
from commons.store.connection import Connection
from commons.store.search import _SEARCHABLE
from commons.store.searches import Searcher

_INSERT = (
    "INSERT INTO retrievals (entry_id, reporter_id, model_id, task_id, query, "
    "rank_position, score_at_retrieval, relevance, version_factor, outcome_score, "
    "excluded, revision, prompt_version_id, using_agent, search_id, path, injected, "
    "template_version_id, tokens_injected, error_signature_hash, check_event_id, pointed_by, "
    "holdout_rate) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
    "%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)


def _row(
    hit: SearchHit, rank: int, task_id: UUID, query: str | None, searcher: Searcher
) -> tuple[object, ...]:
    agent = searcher.agent.as_json()
    return (
        hit.entry_id,
        searcher.reporter_id,
        searcher.model_id,
        task_id,
        query,
        rank,
        hit.score,
        hit.relevance,
        hit.version_factor,
        hit.outcome_score,
        searcher.excluded,
        hit.revision,
        searcher.prompt_version_id,
        None if agent is None else Jsonb(agent),
    )


def record_retrievals(
    conn: Connection,
    request: SearchRequest,
    hits: list[SearchHit],
    searcher: Searcher,
    search_id: UUID,
    path: PullPath = "search",
) -> None:
    """Log one retrievals row per returned entry, with its rank, score and score factors."""
    with conn.cursor() as cursor:
        cursor.executemany(
            _INSERT,
            [
                (
                    *_row(hit, rank, request.task_id, request.query, searcher),
                    search_id,
                    path,
                    True,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                )
                for rank, hit in enumerate(hits, start=1)
            ],
        )


@dataclass(frozen=True)
class Push:
    """One entry a push path chose: rendered for the agent, or withheld by the holdout."""

    hit: SearchHit
    tokens: int  # what it adds (or would have added) to the agent's context
    injected: bool
    holdout_rate: float | None  # the rate it was drawn at; None when no draw was made
    check_event_id: UUID | None = None  # the failed command run that cued it (MIT-953)


@dataclass(frozen=True)
class Pushed:
    """What the push paths already did in a task, for the per-session limits."""

    # every entry a push path chose, injected or held out, and every entry `search` showed:
    # pushing one the agent already has would also put a shown push's holdout check on the
    # earlier search row's arm (MIT-958)
    entries: frozenset[UUID]
    tokens: int  # tokens actually injected
    signatures: frozenset[str]  # error signatures the failure paths answered


@dataclass(frozen=True)
class PushLog:
    """Where a push path's retrievals rows go and what they share."""

    task_id: UUID
    path: PushPath | Literal["fallback"]  # the fallback on a miss shares the push limits
    # the redacted cue in full_trace, else None: a push's cue is local session text (a
    # command's output, a prompt), kept only where traces are shared (DESIGN.md §6)
    query: str | None
    template_version_id: UUID
    signature: str | None = None  # the error signature hash a failure push answered


def record_pushes(conn: Connection, log: PushLog, pushes: list[Push], searcher: Searcher) -> None:
    """Log one retrievals row per entry a push path chose, held out or not (MIT-950)."""
    with conn.cursor() as cursor:
        cursor.executemany(
            _INSERT,
            [
                (
                    *_row(push.hit, rank, log.task_id, log.query, searcher),
                    None,
                    log.path,
                    push.injected,
                    log.template_version_id,
                    push.tokens,
                    log.signature,
                    push.check_event_id,
                    None,
                    push.holdout_rate,
                )
                for rank, push in enumerate(pushes, start=1)
            ],
        )


def pushed_in_task(conn: Connection, task_id: UUID) -> Pushed:
    """Return the entries already retrieved in this task and the tokens pushes injected."""
    rows = conn.execute(
        "SELECT entry_id, CASE WHEN injected AND path = ANY(%(paths)s) "
        "THEN coalesce(tokens_injected, 0) ELSE 0 END, "
        "CASE WHEN path = ANY(%(paths)s) THEN error_signature_hash END "
        "FROM retrievals WHERE task_id = %(task)s",
        {"task": task_id, "paths": [*PUSH_PATHS, "fallback"]},
    ).fetchall()
    return Pushed(
        entries=frozenset(entry for entry, *_ in rows),
        tokens=sum(tokens for _, tokens, _ in rows),
        signatures=frozenset(signature for *_, signature in rows if signature is not None),
    )


# Entries a push showed in full in this task, with the failed run that cued each, while the
# latest run of that command in the task still fails and the entry is still approved. The Stop
# pointer showed only ids, so its rows are left out.
_STILL_FAILING = """
SELECT DISTINCT ON (r.entry_id) r.entry_id, r.check_event_id, r.created_at
FROM retrievals r
JOIN task_events c ON c.id = r.check_event_id
JOIN entries e ON e.id = r.entry_id
WHERE r.task_id = %(task)s AND r.injected AND r.path <> 'stop' AND e.status = 'approved'
  AND {searchable}
  AND (
      SELECT (l.data->>'exit_code')::int FROM task_events l
      WHERE l.task_id = %(task)s AND l.kind = 'command_run' AND l.data->>'key' = c.data->>'key'
      ORDER BY l.created_at DESC LIMIT 1
  ) <> 0
ORDER BY r.entry_id, r.created_at
""".replace("{searchable}", _SEARCHABLE)


def still_failing_pushes(conn: Connection, task_id: UUID) -> list[tuple[UUID, UUID]]:
    """Entries pushed in this task whose check still fails, with that check, first pushed first."""
    rows = conn.execute(_STILL_FAILING, {"task": task_id}).fetchall()
    return [(entry, check) for entry, check, _ in sorted(rows, key=lambda row: row[2])]


def pointing_push(
    conn: Connection, task_id: UUID, entry_id: UUID, reporter_id: UUID
) -> UUID | None:
    """Return the latest push that showed this entry in the task, if one did."""
    row = conn.execute(
        "SELECT id FROM retrievals WHERE task_id = %s AND entry_id = %s AND reporter_id = %s "
        "AND path = ANY(%s) AND injected ORDER BY created_at DESC LIMIT 1",
        (task_id, entry_id, reporter_id, list(PUSH_PATHS)),
    ).fetchone()
    return None if row is None else row[0]


def pointed_task(conn: Connection, entry_id: UUID, reporter_id: UUID) -> UUID | None:
    """Return the task of the latest push that showed this entry to the reporter in the last day."""
    row = conn.execute(
        "SELECT task_id FROM retrievals WHERE entry_id = %s AND reporter_id = %s "
        "AND path = ANY(%s) AND injected AND created_at > now() - interval '1 day' "
        "ORDER BY created_at DESC LIMIT 1",
        (entry_id, reporter_id, list(PUSH_PATHS)),
    ).fetchone()
    return None if row is None else row[0]


@dataclass(frozen=True)
class Get:
    """One entry an agent expanded with `commons_get`, and the push that pointed to it."""

    task_id: UUID
    hit: SearchHit
    path: PullPath
    pointed_by: UUID | None


def record_get(conn: Connection, get: Get, searcher: Searcher) -> None:
    """Log the retrievals row of a `commons_get` call: the whole entry entered the context."""
    conn.execute(
        _INSERT,
        (
            *_row(get.hit, 1, get.task_id, None, searcher),
            None,
            get.path,
            True,
            None,
            get.hit.approx_tokens(),
            None,
            None,
            get.pointed_by,
            None,
        ),
    )
