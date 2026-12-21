from dataclasses import dataclass, replace

from commons.domain.entries import EntryStatus
from commons.domain.errors import InvalidInputError, NotFoundError
from commons.domain.prompts import PromptVersion
from commons.domain.reviews import PendingEntry, ReviewRequest, review_state, validate_review
from commons.privacy.redaction import scrub
from commons.service.identity import current_agent, current_model, current_reporter
from commons.service.trust import demote
from commons.store.connection import Connection
from commons.store.prompt_versions import prompt_version_id
from commons.store.reviews import (
    add_review,
    entry_reviews,
    locked_entry_status,
    pending_entries,
    proposer_and_risk,
    set_review_state,
)

PENDING_LIMIT = 50


@dataclass(frozen=True)
class ReviewResult:
    """The entry's state after the review."""

    status: EntryStatus
    human_reviewed: bool


def review(
    conn: Connection,
    request: ReviewRequest,
    *,
    prompt: PromptVersion | None = None,
    model: str | None = None,
) -> ReviewResult:
    """Record a review by this machine's reporter and update the entry (decision 0005).

    `prompt` is the text the MCP server served the reviewing agent; an agent review records
    it with the calling agent and its `model` (note §17).
    """
    validate_review(request)
    if request.reason is not None:
        request = replace(request, reason=scrub(request.reason))
    with conn.transaction():
        reviewer = current_reporter(conn)
        current = locked_entry_status(conn, request.entry_id)
        if current is None:
            msg = f"No entry {request.entry_id}."
            raise NotFoundError(msg)
        if current == "retired":
            msg = "Entry is retired; it can no longer be reviewed."
            raise InvalidInputError(msg)
        if request.source == "agent":
            served = (
                current_agent().as_json(),
                current_model(conn, model),
                prompt_version_id(conn, prompt),
            )
            add_review(conn, request, reviewer, served)
        else:
            add_review(conn, request, reviewer)
        status, human_reviewed = review_state(entry_reviews(conn, request.entry_id))
        set_review_state(conn, request.entry_id, status, human_reviewed=human_reviewed)
        if request.source == "human" and request.decision == "reject":
            proposer, risky = proposer_and_risk(conn, request.entry_id)
            if risky:
                demote(conn, proposer)  # a risky entry costs the proposer their trust (0028)
    return ReviewResult(status=status, human_reviewed=human_reviewed)


def pending(conn: Connection) -> list[PendingEntry]:
    """Entries awaiting a human review: hardest error signature first, then oldest."""
    return pending_entries(conn, PENDING_LIMIT)
