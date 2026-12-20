"""Decay and absorption flags for status, `commons report` and the Entries page (MIT-965).

Flags are advice for a human: nothing here retires, edits or reopens an entry.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import get_args
from uuid import UUID

from commons.domain.decay import DecayFlag, DecayKind, ModelUse, VersionOutcome
from commons.ranking.decay import (
    DORMANT_DAYS,
    WEEKS,
    absorbed,
    share_trend,
    success_fell,
    version_drop,
)
from commons.store import decay
from commons.store.connection import Connection

_KIND_ORDER = {kind: index for index, kind in enumerate(get_args(DecayKind))}
Reason = tuple[DecayKind, str, dict[str, str] | None]


def decay_flags(conn: Connection) -> list[DecayFlag]:
    """Flag every live entry that is stale, absorbed or dormant; stale ones first."""
    symptoms = decay.live_entries(conn)
    weekly, searches = decay.weekly_retrievals(conn, WEEKS)
    uses = decay.model_uses(conn, WEEKS)
    versions = decay.version_outcomes(conn)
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
        )
        for entry_id, symptom in symptoms.items()
        for kind, reason, fixed_in in [
            *_stale(versions.get(entry_id, []), snapshots.get(entry_id, [])),
            *_absorbed(uses.get(entry_id, [])),
            *_dormant(entry_id, dormant),
        ]
    ]
    return sorted(flags, key=lambda f: (_KIND_ORDER[f.kind], f.symptom))


def _stale(
    versions: Sequence[VersionOutcome], snapshots: Sequence[tuple[float | None, float | None]]
) -> list[Reason]:
    if drop := version_drop(versions):
        library, version, before, after = drop
        reason = (
            f"helpful rate fell from {before:.0%} to {after:.0%} at {library} {version}: "
            f"retire candidate, fixed_in {library} {version}"
        )
        return [("stale", reason, {"library": library, "version": version})]
    if fell := success_fell(snapshots):
        return [
            (
                "stale",
                f"still used, but success rate fell from {fell[0]:.0%} to {fell[1]:.0%}",
                None,
            )
        ]
    return []


def _absorbed(uses: Sequence[ModelUse]) -> list[Reason]:
    pair = absorbed(uses)
    return (
        []
        if pair is None
        else [("absorbed", f"{pair[1]} rarely hits it while {pair[0]} still does", None)]
    )


def _dormant(entry_id: UUID, dormant: Mapping[UUID, datetime | None]) -> list[Reason]:
    if entry_id not in dormant:
        return []
    last = dormant[entry_id]
    seen = "never retrieved" if last is None else f"last {last:%Y-%m-%d}"
    return [("dormant", f"not retrieved in {DORMANT_DAYS} days ({seen})", None)]
