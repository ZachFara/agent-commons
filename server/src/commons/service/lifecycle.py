"""Entry lifecycle (decision 0026): admins edit, supersede, retire and restore entries.

Every edit is a new revision that goes through the same validation and redaction as
`propose`. Retirement and restoring are human reviews, so they are reversible and recorded.
"""

import os
from dataclasses import replace
from itertools import groupby
from uuid import UUID

from commons.domain.entries import Proposal, validate_proposal
from commons.domain.errors import InvalidInputError
from commons.domain.lifecycle import (
    AUTO_RETIRED_FLAG,
    RETIRE_UNHELPFUL_DAYS,
    RETIRE_WINDOW_DAYS,
    CreditedVerdict,
    FixedIn,
    harmful_enough,
    reporters_needed,
    require_reason,
    retire_harmful_rate,
)
from commons.domain.reviews import ReviewDecision, ReviewRequest, review_state
from commons.privacy.redaction import redact_proposal, scrub
from commons.privacy.risks import scan_proposal
from commons.ranking.decay import at_or_after, model_drop, version_drop
from commons.service import rescan
from commons.service.anchors import store_derived
from commons.service.identity import current_pseudonym, current_reporter
from commons.store import lifecycle as store
from commons.store.connection import Connection
from commons.store.entries import drop_observed, set_risk_report
from commons.store.reviews import add_review, entry_reviews, set_review_state
from commons.store.trust import reopen


def edit_entry(conn: Connection, entry_id: UUID, content: Proposal, reason: str) -> int:
    """Store edited text as the entry's next revision; return its number."""
    why = scrub(require_reason(reason))
    validate_proposal(content)
    with conn.transaction():
        entry = store.locked_entry(conn, entry_id)
        # The editor leaves failed approaches and docs_say as they were; the risk report still
        # covers them.
        kept = replace(
            content,
            failed_approaches=tuple(entry["failed_approaches"]),
            docs_say=entry["docs_say"],
        )
        redacted, report = redact_proposal(kept)
        redacted, risks = scan_proposal(redacted)
        revision = int(entry["revision"]) + 1
        edit = ("human", current_pseudonym(conn), why)
        store.add_revision(conn, entry_id, revision, (redacted, report), edit)
        set_risk_report(conn, entry_id, risks)
        if redacted.symptom != entry["symptom"]:  # a new symptom: its own signature (MIT-1043)
            drop_observed(conn, entry_id)
        store_derived(conn, entry_id, redacted.symptom, redacted.fix, redacted.environment)
    return revision


def retire(
    conn: Connection,
    entry_id: UUID,
    reason: str,
    *,
    fixed_in: FixedIn | None = None,
    superseded_by: UUID | None = None,
) -> None:
    """Take an entry out of search, saying why, and what fixed or replaced it.

    A superseded entry never shows again; one with `fixed_in` still shows to callers on a
    version before the fix, marked as fixed (decision 0025's version awareness).
    """
    why = scrub(require_reason(reason))
    with conn.transaction():
        entry = store.locked_entry(conn, entry_id)
        if entry["status"] != "approved":
            msg = f"Only approved entries can be retired; this one is {entry['status']}."
            raise InvalidInputError(msg)
        if superseded_by is not None:
            _check_successor(conn, entry_id, superseded_by)
        _review(conn, entry_id, "retire", why)
        store.set_retirement(conn, entry_id, fixed_in, superseded_by)


def restore(conn: Connection, entry_id: UUID, reason: str) -> None:
    """Return a retired or superseded entry to search, rescanned for risks (decision 0029).

    A rescan skips entries out of search, so the patterns may have changed since this one's
    report was written. The rescan's rules apply, reopening included.
    """
    why = scrub(require_reason(reason))
    with conn.transaction():
        entry = store.locked_entry(conn, entry_id)
        if entry["status"] != "retired":
            msg = f"Only retired entries can be restored; this one is {entry['status']}."
            raise InvalidInputError(msg)
        _review(conn, entry_id, "restore", why)
        store.set_retirement(conn, entry_id, None, None)
        rescan.rescan_entry(conn, entry_id)


def auto_retire(conn: Connection) -> tuple[list[UUID], list[UUID]]:
    """Retire entries that turned harmful or haven't helped in a long time; return what changed.

    Note section 9, MIT-1029. Returns (retired, sent back to the queue). An entry a human
    approved, and any entry the version rule finds, isn't retired outright: it is pulled from
    retrieval and goes back to the queue flagged, for a human to decide. Each change is an
    automatic review with its reason, which the dashboard lists until a human acts; a restore
    or approval starts the count over. Runs with `commons rank`, inside its transaction.
    """
    threshold = retire_harmful_rate(os.environ.get("COMMONS_RETIRE_HARMFUL_RATE"))
    # Relaxed only for a store of one reporter, never by process context: admin commands
    # (rank, correct, purges) run against the shared store from a plain CLI too.
    shared = not store.single_reporter(conn)
    found: dict[UUID, tuple[UUID, str, bool]] = {}  # entry: (author, reason, retire outright)
    verdicts = store.credited_verdicts(conn, RETIRE_WINDOW_DAYS, shared=shared)
    for (entry_id, author, human), group in groupby(sorted(verdicts, key=_key), key=_key):
        same = list(group)
        if reason := _harm_in(same, f"in {RETIRE_WINDOW_DAYS} days", threshold, shared=shared):
            found[entry_id] = (author, reason, not human)
        elif reason := _version_harm(same, threshold, shared=shared):
            found[entry_id] = (author, reason, False)
    for entry_id, author, human in store.unhelpful_entries(
        conn, RETIRE_UNHELPFUL_DAYS, shared=shared
    ):
        reason = f"no credited helpful verdict in {RETIRE_UNHELPFUL_DAYS} days"
        found.setdefault(entry_id, (author, reason, not human))
    for entry_id, (author, reason, outright) in found.items():
        if not outright:
            reopen(conn, [entry_id], f"{AUTO_RETIRED_FLAG}{reason}; for a human to decide")
            continue
        # Automatic reviews name the entry's author, as automatic approvals and reopens do.
        request = ReviewRequest(entry_id, "retire", f"{reason}: {_AUTO}", "auto")
        add_review(conn, request, reviewed_by=author)
        status, human = review_state(entry_reviews(conn, entry_id))
        set_review_state(conn, entry_id, status, human_reviewed=human)
    retired = [entry_id for entry_id, (_a, _r, outright) in found.items() if outright]
    return retired, [entry_id for entry_id in found if entry_id not in retired]


_AUTO = "retired automatically (MIT-1029)"


def _key(verdict: CreditedVerdict) -> tuple[UUID, UUID, bool]:
    return verdict.entry_id, verdict.author, verdict.human_reviewed


def _version_harm(verdicts: list[CreditedVerdict], threshold: float, *, shared: bool) -> str | None:
    """Say why verdicts from the version where the helpful rate fell show harm, if they do.

    A library version is looked for within each model's own verdicts (oldest model first), so
    a model change can't pass for a library one; then across model versions. Askers declare
    their versions, so each side of the cut needs enough distinct reporters of its own.
    """
    ordered = sorted(verdicts, key=lambda v: (v.use.model_seen, v.use.model))
    for model, group in groupby(ordered, key=lambda v: v.use.model):
        same = list(group)
        if not (drop := version_drop([v.use for v in same])):
            continue
        library, version = drop[0], drop[1]
        # "0.0" is the lowest version: these askers named the library with a version.
        named = [v for v in same if at_or_after(v.use, library, "0.0")]
        after = [v for v in named if at_or_after(v.use, library, version)]
        before = [v for v in named if not at_or_after(v.use, library, version)]
        where = f"from {library} {version} on with {model}"
        if _enough_reporters(before, shared=shared) and (
            reason := _harm_in(after, where, threshold, shared=shared)
        ):
            return reason
    if by_model := model_drop([v.use for v in ordered]):
        first = next(i for i, v in enumerate(ordered) if v.use.model == by_model[0])
        if _enough_reporters(ordered[:first], shared=shared):
            return _harm_in(ordered[first:], f"from {by_model[0]} on", threshold, shared=shared)
    return None


def _enough_reporters(verdicts: list[CreditedVerdict], *, shared: bool) -> bool:
    return len({v.reporter for v in verdicts}) >= reporters_needed(shared=shared)


def _harm_in(
    verdicts: list[CreditedVerdict], where: str, threshold: float, *, shared: bool
) -> str | None:
    harmful = [v for v in verdicts if not v.use.success]
    reporters = len({v.reporter for v in harmful})
    if not harmful_enough(len(harmful), len(verdicts), reporters, threshold, shared=shared):
        return None
    return (
        f"harmful rate: credited {len(harmful)} of {len(verdicts)} "
        f"({len(harmful) / len(verdicts):.0%}) from {reporters} "
        f"reporter{'' if reporters == 1 else 's'} {where}, above {threshold:.0%}"
    )


def mark_superseded(conn: Connection, entry_id: UUID, successor: UUID) -> None:
    """Point a rejected duplicate at the entry it duplicates (decision 0027)."""
    _check_successor(conn, entry_id, successor)
    store.set_retirement(conn, entry_id, None, successor)


def _check_successor(conn: Connection, entry_id: UUID, successor: UUID) -> None:
    if successor == entry_id:
        msg = "An entry can't supersede itself."
        raise InvalidInputError(msg)
    if store.entry_status(conn, successor) != "approved":
        msg = f"The replacement {successor} must be an approved entry."
        raise InvalidInputError(msg)


def _review(conn: Connection, entry_id: UUID, decision: ReviewDecision, reason: str) -> None:
    request = ReviewRequest(entry_id, decision, reason, "human")
    add_review(conn, request, reviewed_by=current_reporter(conn))
    status, human = review_state(entry_reviews(conn, entry_id))
    set_review_state(conn, entry_id, status, human_reviewed=human)
