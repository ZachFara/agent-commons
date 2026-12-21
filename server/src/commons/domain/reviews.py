import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from commons.domain.entries import EntryStatus
from commons.domain.errors import InvalidInputError
from commons.domain.judge import parse_answers
from commons.domain.prompts import PromptVersion, prompt_file, prompt_version

# Mirror the Postgres enums review_decision and review_source.
# retire and restore are admin lifecycle actions (decision 0026), never agent reviews.
ReviewDecision = Literal["approve", "reject", "retire", "restore", "reopen"]
ReviewSource = Literal["agent", "human", "auto"]  # auto: trust (0028) or harmful rate (MIT-1029)
REVIEW_DECISIONS: tuple[ReviewDecision, ...] = ("approve", "reject")

_STATUS_FOR: dict[ReviewDecision, EntryStatus] = {
    "approve": "approved",
    "reject": "rejected",
    "retire": "retired",
    "restore": "approved",
    "reopen": "pending",
}


@dataclass(frozen=True)
class ReviewRequest:
    """One reviewer's decision on an entry (decision 0005)."""

    entry_id: UUID
    decision: ReviewDecision
    reason: str | None
    source: ReviewSource


def validate_review(request: ReviewRequest) -> None:
    """Rejections need a reason, so the proposer's agent can learn from them."""
    if request.decision == "reject" and not (request.reason or "").strip():
        msg = "reason is required when rejecting."
        raise InvalidInputError(msg)


def review_state(
    reviews: Sequence[tuple[ReviewDecision, ReviewSource]],
) -> tuple[EntryStatus, bool]:
    """Return (status, human_reviewed) from reviews in the order they were made.

    A reopen starts over. After it, status follows the latest human decision (including
    retire and restore) if there is one, else the latest agent or automatic one; an automatic
    retire (a harmful rate, MIT-1029) wins over the human decisions before it. Only a human
    approve or reject counts as human-reviewed: retiring and restoring don't judge the content.
    """
    reopened = [i for i, (decision, _source) in enumerate(reviews) if decision == "reopen"]
    since = list(reviews[reopened[-1] :]) if reopened else list(reviews)
    human = [decision for decision, source in since if source == "human"]
    deciding = human or [decision for decision, _source in since]
    if since and since[-1] == ("retire", "auto"):
        deciding = ["retire"]
    status: EntryStatus = _STATUS_FOR[deciding[-1]] if deciding else "pending"
    return status, any(decision in REVIEW_DECISIONS for decision in human)


@dataclass(frozen=True)
class PendingEntry:
    """An entry awaiting a (human) review, with what a reviewer needs to judge it."""

    entry_id: UUID
    created_at: datetime
    status: EntryStatus
    symptom: str
    environment: dict[str, object]
    cause: str
    fix: str
    repro: str | None
    domains: list[str]
    proposed_by_model: str
    agent_reviews: int
    redaction_report: dict[str, object]
    risk_report: dict[str, object]


# The agent reviewer (the note's section 15, MIT-1028): yes/no rubric items, approved only when
# every one is yes. Its prompt and rubric live in prompts/review.toml.
_REVIEWER = prompt_file("review")
REVIEW_RUBRIC: tuple[tuple[str, str], ...] = tuple(_REVIEWER.table("rubric").items())


@dataclass(frozen=True)
class ReviewedEntry:
    """What the agent reviewer sees of an entry: its text and the risk scanner's labels."""

    symptom: str
    environment: dict[str, object]
    cause: str
    fix: str
    repro: str | None
    risks: tuple[str, ...]


def reviewer_prompt_version() -> PromptVersion:
    """Return the reviewer's prompt and rubric as one `review` version; its reviews point at it."""
    surfaces = {"prompt": _REVIEWER.text("prompt"), "rubric": json.dumps(REVIEW_RUBRIC)}
    return prompt_version("reviewer", surfaces, kind="review")


def render_reviewer_prompt(entry: ReviewedEntry) -> str:
    """Fill the reviewer's prompt with one entry; who proposed it and with which model stay out."""
    return _REVIEWER.text("prompt").format(
        symptom=entry.symptom,
        environment=json.dumps(entry.environment, sort_keys=True),
        cause=entry.cause,
        fix=entry.fix,
        repro=entry.repro or "(none)",
        risks=", ".join(entry.risks) or "nothing",
        questions="\n".join(f"{key}: {question}" for key, question in REVIEW_RUBRIC),
    )


@dataclass(frozen=True)
class AgentVerdict:
    """The review the reviewer's answers make: an unanswered or unclear item counts as no."""

    decision: ReviewDecision
    reason: str
    score: float  # the share of rubric items answered yes


def agent_verdict(answer: str) -> AgentVerdict:
    """Read the reviewer's `key: yes|no` lines into an approve, or a reject naming each no."""
    answers = parse_answers(answer, REVIEW_RUBRIC)
    noes = [key for key, _ in REVIEW_RUBRIC if answers.get(key) is not True]
    score = 1 - len(noes) / len(REVIEW_RUBRIC)
    if noes:
        return AgentVerdict("reject", f"agent reviewer: no on {', '.join(noes)}", score)
    return AgentVerdict("approve", "agent reviewer: every rubric item yes", score)
