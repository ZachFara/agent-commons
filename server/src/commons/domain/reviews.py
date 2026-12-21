import json
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from commons.domain.entries import EntryStatus
from commons.domain.errors import InvalidInputError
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
    docs_say: str | None  # a correction's claim about the docs: published, so reviewed too
    domains: list[str]
    proposed_by_model: str
    agent_reviews: int
    redaction_report: dict[str, object]
    risk_report: dict[str, object]
    # The error the entry is pushed on, when capture took it from the recovery, not the symptom
    # (MIT-1043): {error_type, message_template}; the template is empty outside full_trace.
    observed_signature: dict[str, str] | None = None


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
    docs_say: str | None = None  # a correction entry's claim about the docs (MIT-1030)


def reviewer_prompt_version() -> PromptVersion:
    """Return the reviewer's prompt and rubric as one `review` version; its reviews point at it."""
    surfaces = {"prompt": _REVIEWER.text("prompt"), "rubric": json.dumps(REVIEW_RUBRIC)}
    return prompt_version("reviewer", surfaces, kind="review")


_ANSWER_TAG = re.compile(r"<(/?)\s*answers\s*>", re.IGNORECASE)
_ANSWER_LINE = re.compile(r"([a-z_]+): (yes|no)")


def _boundary(fields: Sequence[str]) -> str:
    """Return a random fence token no field contains, so entry text can't close its fence."""
    while True:
        token = secrets.token_hex(16)
        if not any(token in field for field in fields):
            return token


def render_reviewer_prompt(entry: ReviewedEntry) -> str:
    """Fill the reviewer's prompt with one entry; who proposed it and with which model stay out.

    Every entry field goes between `<entry TOKEN>` fences with a fresh random TOKEN, and any
    answer-block tag inside a field is defused, so an entry can't plant rubric answers.
    """
    fields = {
        "symptom": entry.symptom,
        "environment": json.dumps(entry.environment, sort_keys=True),
        "docs_say": entry.docs_say or "(not a correction)",
        "cause": entry.cause,
        "fix": entry.fix,
        "repro": entry.repro or "(none)",
    }
    fields = {name: _ANSWER_TAG.sub(r"[\1answers]", text) for name, text in fields.items()}
    return _REVIEWER.text("prompt").format(
        boundary=_boundary(list(fields.values())),
        risks=", ".join(entry.risks) or "nothing",
        questions="\n".join(f"{key}: {question}" for key, question in REVIEW_RUBRIC),
        **fields,
    )


def reviewer_answers(reply: str) -> dict[str, bool]:
    """Read the `<answers>` block that ends the reply; anything malformed answers nothing.

    Only that last block counts, so quoted or planted lines earlier in the reply don't. It must
    hold exactly one bare `key: yes|no` line per rubric item; a repeated key counts as no.
    """
    body, closing, tail = reply.rstrip().rpartition("</answers>")
    _head, opening, block = body.rpartition("<answers>")
    lines = block.strip("\r\n").splitlines()
    if not (closing and opening) or tail or len(lines) != len(REVIEW_RUBRIC):
        return {}
    matches = [_ANSWER_LINE.fullmatch(line.rstrip()) for line in lines]
    if None in matches:
        return {}
    pairs = [(match[1], match[2] == "yes") for match in matches if match]
    keys = [key for key, _ in pairs]
    return {key: answer and keys.count(key) == 1 for key, answer in pairs}


@dataclass(frozen=True)
class AgentVerdict:
    """The review the reviewer's answers make: an unanswered or unclear item counts as no."""

    decision: ReviewDecision
    reason: str
    score: float  # the share of rubric items answered yes


def agent_verdict(answer: str) -> AgentVerdict:
    """Read the reviewer's answer block into an approve, or a reject naming each no."""
    answers = reviewer_answers(answer)
    noes = [key for key, _ in REVIEW_RUBRIC if answers.get(key) is not True]
    score = 1 - len(noes) / len(REVIEW_RUBRIC)
    if noes:
        return AgentVerdict("reject", f"agent reviewer: no on {', '.join(noes)}", score)
    return AgentVerdict("approve", "agent reviewer: every rubric item yes", score)
