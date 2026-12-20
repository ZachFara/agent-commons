from dataclasses import dataclass
from uuid import UUID

from commons.domain.injection import PUSH_PATHS, PullPath, PushPath
from commons.domain.search import SearchHit, SearchRequest
from commons.store.connection import Connection
from commons.store.searches import Searcher

_INSERT = (
    "INSERT INTO retrievals (entry_id, reporter_id, model_id, task_id, query, "
    "rank_position, score_at_retrieval, relevance, version_factor, outcome_score, "
    "excluded, revision, prompt_version_id, search_id, path, injected, template_version_id, "
    "tokens_injected, pointed_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)


def _row(
    hit: SearchHit, rank: int, task_id: UUID, query: str | None, searcher: Searcher
) -> tuple[object, ...]:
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


@dataclass(frozen=True)
class Pushed:
    """What the push paths already did in a task, for the per-session limits."""

    entries: frozenset[UUID]  # every entry a push path chose, injected or held out
    tokens: int  # tokens actually injected


@dataclass(frozen=True)
class PushLog:
    """Where a push path's retrievals rows go and what they share."""

    task_id: UUID
    path: PushPath
    # the redacted cue in full_trace, else None: a push's cue is local session text (a
    # command's output, a prompt), kept only where traces are shared (DESIGN.md §6)
    query: str | None
    template_version_id: UUID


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
                    None,
                )
                for rank, push in enumerate(pushes, start=1)
            ],
        )


def pushed_in_task(conn: Connection, task_id: UUID) -> Pushed:
    """Return the entries the push paths chose in this task and the tokens they injected."""
    rows = conn.execute(
        "SELECT entry_id, injected, coalesce(tokens_injected, 0) FROM retrievals "
        "WHERE task_id = %s AND path = ANY(%s)",
        (task_id, list(PUSH_PATHS)),
    ).fetchall()
    return Pushed(
        entries=frozenset(entry for entry, _, _ in rows),
        tokens=sum(tokens for _, injected, tokens in rows if injected),
    )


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
            get.pointed_by,
        ),
    )
