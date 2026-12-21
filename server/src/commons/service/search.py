from dataclasses import replace
from uuid import UUID, uuid4

from commons.domain.errors import NotFoundError
from commons.domain.injection import PullPath
from commons.domain.models import Agent
from commons.domain.prompts import PromptVersion
from commons.domain.search import SearchHit, SearchRequest, validate_search
from commons.privacy.redaction import scrub
from commons.privacy.search_log import search_record
from commons.service.environments import find_shared, shared_hits
from commons.service.identity import current_agent, current_model, current_reporter, test_traffic
from commons.service.rates import limit
from commons.store.connection import Connection
from commons.store.prompt_versions import prompt_version_id
from commons.store.retrievals import (
    Get,
    pointed_task,
    pointing_push,
    record_get,
    record_retrievals,
)
from commons.store.search import find_entries, searchable_hit
from commons.store.searches import Searcher, privacy_mode, record_search
from commons.store.tasks import latest_task


def call_task(conn: Connection, task_id: UUID | None, entry_id: UUID | None = None) -> UUID:
    """Return the task an MCP call belongs to; agents need not pass one (MIT-1023).

    The id passed wins. Without one: the task of the latest push that showed the caller
    `entry_id`, else the caller's latest session task (SessionStart starts one), else a new id,
    so the retrieval is logged either way.
    """
    if task_id is not None:
        return task_id
    reporter = current_reporter(conn)
    pushed = None if entry_id is None else pointed_task(conn, entry_id, reporter)
    return pushed or latest_task(conn, reporter) or uuid4()


def search(
    conn: Connection,
    request: SearchRequest,
    model: str | None,
    *,
    prompt: PromptVersion | None = None,
    path: PullPath = "search",
) -> list[SearchHit]:
    """Find entries for the request, log the search, and log a retrieval for each one returned.

    The query is matched as given but logged with secrets redacted. Searches that find
    nothing are logged too, so the store's gaps show (decision 0024). `prompt` is the text the
    MCP server served; the search and its retrievals point at it (decision MIT-566). `path`
    is `subagent` when the commons-researcher subagent searched (MIT-954).
    """
    validate_search(request)
    with conn.transaction():
        limit(conn, "search")
        reporter = current_reporter(conn)
        searcher = Searcher(
            reporter_id=reporter,
            model_id=current_model(conn, model),
            prompt_version_id=prompt_version_id(conn, prompt),
            excluded=test_traffic(),  # a test key's searches never count (decision 0030)
            agent=_agent(path),
        )
        hits = find_shared(conn, request)  # the k rule before logging: log what is shown
        mode = privacy_mode(conn, reporter, request.task_id)
        search_id = record_search(conn, search_record(request, hits, mode), searcher)
        logged = replace(request, query=scrub(request.query))
        record_retrievals(conn, logged, hits, searcher, search_id, path)
        return hits


def get(
    conn: Connection,
    entry_id: UUID,
    task_id: UUID,
    model: str | None,
    *,
    prompt: PromptVersion | None,
    path: PullPath,
) -> SearchHit:
    """Return one entry search could show, logging a retrieval linked to the push that named it.

    It counts against the caller's search limit. Pending, rejected and deleted entries are
    NotFoundError, as if they didn't exist (MIT-954).
    """
    with conn.transaction():
        limit(conn, "search")
        hit = searchable_hit(conn, entry_id)
        if hit is None:
            msg = f"No entry {entry_id} that search can show."
            raise NotFoundError(msg)
        hit = shared_hits(conn, [hit])[0]  # the k rule, as search shows it (MIT-970)
        reporter = current_reporter(conn)
        searcher = Searcher(
            reporter_id=reporter,
            model_id=current_model(conn, model),
            prompt_version_id=prompt_version_id(conn, prompt),
            excluded=test_traffic(),
            agent=_agent(path),
        )
        pointed_by = pointing_push(conn, task_id, entry_id, reporter)
        record_get(conn, Get(task_id, hit, path, pointed_by), searcher)
    return hit


def _agent(path: PullPath) -> Agent:
    """Return the calling agent; the commons-researcher subagent marks its calls (MIT-954)."""
    return replace(current_agent(), subagent=True) if path == "subagent" else current_agent()


def preview(conn: Connection, request: SearchRequest) -> list[SearchHit]:
    """Return what `search` would, without logging anything (for humans at the CLI)."""
    validate_search(request)
    return find_entries(conn, request)
