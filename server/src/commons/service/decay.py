"""Decay and absorption flags for status, `commons report` and the Entries page (MIT-965).

Flags are advice for a human: nothing here retires, edits or reopens an entry. Retiring an
entry that turned harmful, also after a version change, or that hasn't helped in a long time
is `lifecycle.auto_retire` (MIT-1029).
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from itertools import groupby
from typing import get_args
from uuid import UUID

from commons.domain.decay import DecayFlag, DecayKind, ModelUse, UsedOutcome
from commons.ranking.decay import (
    DORMANT_DAYS,
    WEEKS,
    absorbed,
    model_drop,
    share_trend,
    success_fell,
    version_drop,
)
from commons.store import decay
from commons.store.connection import Connection

_KIND_ORDER = {kind: index for index, kind in enumerate(get_args(DecayKind))}
Reason = tuple[DecayKind, str, dict[str, str] | None, str | None]


def decay_flags(conn: Connection) -> list[DecayFlag]:
    """Flag every live entry that is stale, absorbed or dormant; stale ones first."""
    symptoms = decay.live_entries(conn)
    weekly, searches = decay.weekly_retrievals(conn, WEEKS)
    uses = decay.model_uses(conn, WEEKS)
    used = decay.used_outcomes(conn)
    snapshots = decay.snapshot_series(conn, WEEKS)
    dormant = decay.dormant_entries(conn, DORMANT_DAYS)
    flags = [
        DecayFlag(
            entry_id,
            symptom,
            kind,
            reason,
            share_trend(weekly.get(entry_id, [0] * WEEKS), searches),
            fixed_in,
            model,
        )
        for entry_id, symptom in symptoms.items()
        for kind, reason, fixed_in, model in [
            *_stale(used.get(entry_id, []), snapshots.get(entry_id, [])),
            *_absorbed(uses.get(entry_id, [])),
            *_dormant(entry_id, dormant),
        ]
    ]
    return sorted(flags, key=lambda f: (_KIND_ORDER[f.kind], f.symptom))


def _stale(
    outcomes: Sequence[UsedOutcome],
    snapshots: Sequence[tuple[datetime, float | None, float | None]],
) -> list[Reason]:
    """At most one stale reason, naming the using model version where the helpful rate fell.

    A library-version fall is looked for within each model's own outcomes (oldest model first),
    so a model change cannot pass for a library one; then a fall across model versions.
    """
    for model, used in groupby(sorted(outcomes, key=_model_order), key=lambda o: o.model):
        if drop := version_drop(list(used)):
            library, version, before, after = drop
            reason = (
                f"helpful rate fell from {before:.0%} to {after:.0%} at {library} {version} "
                f"with {model}: retire candidate, fixed_in {library} {version}"
            )
            return [("stale", reason, {"library": library, "version": version}, model)]
    if by_model := model_drop(outcomes):
        model, before, after = by_model
        reason = f"helpful rate fell from {before:.0%} to {after:.0%} from {model} on"
        return [("stale", reason, None, model)]
    if fell := success_fell(snapshots, outcomes):
        peak, latest, model = fell
        reason = (
            f"still used, but success rate fell from {peak:.0%} to {latest:.0%}; "
            f"first failure after the peak with {model}"
        )
        return [("stale", reason, None, model)]
    return []


def _model_order(outcome: UsedOutcome) -> tuple[datetime, str]:
    return outcome.model_seen, outcome.model


def _absorbed(uses: Sequence[ModelUse]) -> list[Reason]:
    pair = absorbed(uses)
    return (
        []
        if pair is None
        else [("absorbed", f"{pair[1]} rarely hits it while {pair[0]} still does", None, pair[1])]
    )


def _dormant(entry_id: UUID, dormant: Mapping[UUID, datetime | None]) -> list[Reason]:
    if entry_id not in dormant:
        return []
    last = dormant[entry_id]
    seen = "never retrieved" if last is None else f"last {last:%Y-%m-%d}"
    return [("dormant", f"not retrieved in {DORMANT_DAYS} days ({seen})", None, None)]
