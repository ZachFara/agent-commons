from dataclasses import dataclass
from uuid import UUID

from commons.domain.injection import PUSH_PATHS, PushPath
from commons.domain.search import SearchHit, SearchRequest
from commons.store.connection import Connection
from commons.store.searches import Searcher

_INSERT = (
    "INSERT INTO retrievals (entry_id, reporter_id, model_id, task_id, query, "
    "rank_position, score_at_retrieval, relevance, version_factor, outcome_score, "
    "excluded, revision, prompt_version_id, search_id, path, injected, template_version_id, "
    "tokens_injected, holdout_rate) "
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
) -> None:
    """Log one retrievals row per returned entry, with its rank, score and score factors."""
    with conn.cursor() as cursor:
        cursor.executemany(
            _INSERT,
            [
                (
                    *_row(hit, rank, request.task_id, request.query, searcher),
                    search_id,
                    "search",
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
    holdout_rate: float | None  # the rate it was drawn at; None when no draw was made


@dataclass(frozen=True)
class Pushed:
    """What the push paths already did in a task, for the per-session limits."""

    # every entry a push path chose, injected or held out, and every entry `search` showed:
    # pushing one the agent already has would also put a shown push's holdout check on the
    # earlier search row's arm (MIT-958)
    entries: frozenset[UUID]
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
                    push.holdout_rate,
                )
                for rank, push in enumerate(pushes, start=1)
            ],
        )


def pushed_in_task(conn: Connection, task_id: UUID) -> Pushed:
    """Return the entries already retrieved in this task and the tokens pushes injected."""
    rows = conn.execute(
        "SELECT entry_id, CASE WHEN injected AND path = ANY(%s) THEN coalesce(tokens_injected, 0) "
        "ELSE 0 END FROM retrievals WHERE task_id = %s",
        (list(PUSH_PATHS), task_id),
    ).fetchall()
    return Pushed(
        entries=frozenset(entry for entry, _ in rows),
        tokens=sum(tokens for _, tokens in rows),
    )
