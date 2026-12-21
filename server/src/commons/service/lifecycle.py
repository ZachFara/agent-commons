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
    RETIRE_UNHELPFUL_DAYS,
    RETIRE_WINDOW_DAYS,
    CreditedVerdict,
    FixedIn,
    harmful_enough,
    require_reason,
    retire_harmful_rate,
)
from commons.domain.reviews import ReviewDecision, ReviewRequest, review_state
from commons.privacy.redaction import redact_proposal, scrub
from commons.privacy.risks import scan_proposal
from commons.ranking.decay import at_or_after, model_drop, version_drop
from commons.service import rescan
from commons.service.anchors import store_derived
from commons.service.identity import current_pseudonym, current_reporter, is_hosted
from commons.store import lifecycle as store
from commons.store.connection import Connection
from commons.store.entries import set_risk_report
from commons.store.reviews import add_review, entry_reviews, set_review_state


def edit_entry(conn: Connection, entry_id: UUID, content: Proposal, reason: str) -> int:
    """Store edited text as the entry's next revision; return its number."""
    why = scrub(require_reason(reason))
    validate_proposal(content)
    with conn.transaction():
        entry = store.locked_entry(conn, entry_id)
        # The editor leaves failed approaches as they were; the risk report still covers them.
        kept = replace(content, failed_approaches=tuple(entry["failed_approaches"]))
        redacted, report = redact_proposal(kept)
        redacted, risks = scan_proposal(redacted)
        revision = int(entry["revision"]) + 1
        edit = ("human", current_pseudonym(conn), why)
        store.add_revision(conn, entry_id, revision, (redacted, report), edit)
        set_risk_report(conn, entry_id, risks)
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


def auto_retire(conn: Connection) -> list[UUID]:
    """Retire every entry that turned harmful or hasn't helped in a long time; return them.

    Note section 9, MIT-1029. Each gets an automatic retire review with its reason, which the
    dashboard lists until a human restores the entry; restoring starts the count over. Runs
    with `commons rank`, inside its transaction.
    """
    threshold = retire_harmful_rate(os.environ.get("COMMONS_RETIRE_HARMFUL_RATE"))
    # A local store is one reporter for the whole machine: its own hook-observed verdicts count.
    hosted = is_hosted()
    reasons: dict[UUID, tuple[UUID, str]] = {}
    found = store.credited_verdicts(conn, RETIRE_WINDOW_DAYS, own=not hosted)
    for (entry_id, author), verdicts in groupby(sorted(found, key=_entry_key), key=_entry_key):
        if reason := _harmful(list(verdicts), threshold, hosted=hosted):
            reasons[entry_id] = (author, reason)
    for entry_id, author in store.unhelpful_entries(conn, RETIRE_UNHELPFUL_DAYS):
        reasons.setdefault(
            entry_id,
            (author, f"no credited helpful verdict in {RETIRE_UNHELPFUL_DAYS} days: {_AUTO}"),
        )
    for entry_id, (author, reason) in reasons.items():
        # Automatic reviews name the entry's author, as automatic approvals and reopens do.
        add_review(conn, ReviewRequest(entry_id, "retire", reason, "auto"), reviewed_by=author)
        status, human = review_state(entry_reviews(conn, entry_id))
        set_review_state(conn, entry_id, status, human_reviewed=human)
    return list(reasons)


_AUTO = "retired automatically (MIT-1029)"


def _entry_key(verdict: CreditedVerdict) -> tuple[UUID, UUID]:
    return verdict.entry_id, verdict.author


def _harmful(verdicts: list[CreditedVerdict], threshold: float, *, hosted: bool) -> str | None:
    """Why the credited verdicts retire the entry: harmful in the window, or since a version."""
    recent = [v for v in verdicts if v.recent]
    return _harm_in(
        recent, f"in {RETIRE_WINDOW_DAYS} days", threshold, hosted=hosted
    ) or _version_harm(verdicts, threshold, hosted=hosted)


def _version_harm(verdicts: list[CreditedVerdict], threshold: float, *, hosted: bool) -> str | None:
    """Say why verdicts from the version where the helpful rate fell retire the entry, if so.

    A library version is looked for within each model's own verdicts (oldest model first), so
    a model change can't pass for a library one; then across model versions.
    """
    ordered = sorted(verdicts, key=lambda v: (v.use.model_seen, v.use.model))
    for model, group in groupby(ordered, key=lambda v: v.use.model):
        same = list(group)
        if (drop := version_drop([v.use for v in same])) and (
            reason := _harm_in(
                [v for v in same if at_or_after(v.use, drop[0], drop[1])],
                f"from {drop[0]} {drop[1]} on with {model}",
                threshold,
                hosted=hosted,
            )
        ):
            return reason
    if by_model := model_drop([v.use for v in ordered]):
        first = next(i for i, v in enumerate(ordered) if v.use.model == by_model[0])
        return _harm_in(ordered[first:], f"from {by_model[0]} on", threshold, hosted=hosted)
    return None


def _harm_in(
    verdicts: list[CreditedVerdict], where: str, threshold: float, *, hosted: bool
) -> str | None:
    harmful = [v for v in verdicts if not v.use.success]
    reporters = len({v.reporter for v in harmful})
    if not harmful_enough(len(harmful), len(verdicts), reporters, threshold, hosted=hosted):
        return None
    return (
        f"credited harmful rate {len(harmful)} of {len(verdicts)} "
        f"({len(harmful) / len(verdicts):.0%}) from {reporters} "
        f"reporter{'' if reporters == 1 else 's'} {where}, above "
        f"{threshold:.0%}: {_AUTO}"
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
