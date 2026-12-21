"""Decay and absorption rules (DESIGN.md §7 "v1", note section 9, MIT-965). Pure: no I/O."""

from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from statistics import fmean
from typing import TypeVar

from commons.domain.decay import ModelUse, UsedOutcome
from commons.domain.search import major_minor

WEEKS = 8  # the trend window
DORMANT_DAYS = 60
DROP = 0.3  # a rate fall this large counts as falling
MIN_SAMPLES = 3  # outcomes on each side of a version, or an older model's retrievals
MIN_SEARCHES = 20  # a newer model's searches before its silence means anything
STILL_USED = 0.5  # stale by snapshots needs the used rate to hold at least this high
ABSORBED_RATIO = 0.5  # a newer model hitting the entry at most this share of an older one's rate

K = TypeVar("K", tuple[int, int], tuple[datetime, str])  # a library version, or a model


def slope(values: Sequence[float]) -> float:
    """Least-squares slope of values at x = 0, 1, 2, ...; 0 for fewer than two values."""
    n = len(values)
    if n <= 1:
        return 0.0
    mean_x, mean_y = (n - 1) / 2, fmean(values)
    rise = sum((x - mean_x) * (y - mean_y) for x, y in enumerate(values))
    return rise / sum((x - mean_x) ** 2 for x in range(n))


def share_trend(retrievals: Sequence[int], searches: Sequence[int]) -> float:
    """Weekly change in retrievals per 100 searches, weeks oldest first.

    Searches stand in for the volume of matching queries: a retrieval needs a matching query,
    so a falling share with steady volume means fewer queries match the entry.
    """
    shares = [100 * r / s if s else 0.0 for r, s in zip(retrievals, searches, strict=True)]
    return slope(shares)


def _cut(rows: Sequence[tuple[K, bool]]) -> tuple[K, float, float] | None:
    """(first key after, rate before, rate after) at the cut where the helpful rate fell most.

    A cut counts when each side has MIN_SAMPLES outcomes and the rate falls by DROP or more.
    """
    best: tuple[K, float, float] | None = None
    for cut in sorted({key for key, _ in rows}):
        before = [success for key, success in rows if key < cut]
        after = [success for key, success in rows if key >= cut]
        if min(len(before), len(after)) < MIN_SAMPLES:
            continue
        rate_before, rate_after = fmean(before), fmean(after)
        if rate_before - rate_after >= DROP and (
            best is None or rate_before - rate_after > best[1] - best[2]
        ):
            best = (cut, rate_before, rate_after)
    return best


def version_drop(outcomes: Sequence[UsedOutcome]) -> tuple[str, str, float, float] | None:
    """(library, first version, rate before, rate after) where the helpful rate fell most.

    Versions compare by major.minor; None if no cut counts (see _cut).
    """
    by_library: dict[str, list[tuple[tuple[int, int], bool]]] = defaultdict(list)
    for outcome in outcomes:
        for library, asked in outcome.libraries.items():
            if (version := major_minor(asked)) is not None:
                by_library[library.lower()].append(((version[0], version[1] or 0), outcome.success))
    best: tuple[str, str, float, float] | None = None
    for library, rows in sorted(by_library.items()):
        if (cut := _cut(rows)) and (best is None or cut[1] - cut[2] > best[2] - best[3]):
            best = (library, f"{cut[0][0]}.{cut[0][1]}", cut[1], cut[2])
    return best


def at_or_after(outcome: UsedOutcome, library: str, version: str) -> bool:
    """Whether the asker ran `library` at `version` or later, as version_drop names them."""
    cut = major_minor(version)
    return cut is not None and any(
        name.lower() == library
        and (asked_version := major_minor(asked)) is not None
        and (asked_version[0], asked_version[1] or 0) >= (cut[0], cut[1] or 0)
        for name, asked in outcome.libraries.items()
    )


def model_drop(outcomes: Sequence[UsedOutcome]) -> tuple[str, float, float] | None:
    """(first model, rate before, rate after) where the helpful rate fell most across models.

    Models are ordered by when each was first seen (its version order); see _cut.
    """
    cut = _cut([((o.model_seen, o.model), o.success) for o in outcomes])
    return None if cut is None else (cut[0][1], cut[1], cut[2])


def success_fell(
    snapshots: Sequence[tuple[datetime, float | None, float | None]],
    outcomes: Sequence[UsedOutcome],
) -> tuple[float, float, str] | None:
    """(peak, latest, model) when the latest used rate holds but success fell by DROP.

    `snapshots` are (computed_at, used_rate, success_rate), oldest first (DESIGN.md §7: still
    used, no longer working, is going stale). Snapshot rates are all-time shares, so a fall
    counts only with MIN_SAMPLES used outcomes after the peak; `model` made the first failure
    among them.
    """
    if not snapshots:
        return None
    _, used, latest = snapshots[-1]
    if used is None or latest is None or used < STILL_USED:
        return None
    # The latest snapshot at the peak rate: outcomes after it are the ones that pulled it down.
    peak_at, peak = max(
        ((at, rate) for at, _, rate in reversed(snapshots) if rate is not None),
        key=lambda row: row[1],
    )
    since = sorted((o for o in outcomes if o.at > peak_at), key=lambda o: o.at)
    failed = next((o.model for o in since if not o.success), None)
    if peak - latest < DROP or len(since) < MIN_SAMPLES or failed is None:
        return None
    return peak, latest, failed


def absorbed(uses: Sequence[ModelUse]) -> tuple[str, str] | None:
    """(older model, newer model) when the newer one rarely hits the entry and the older still does.

    shortcut: rates are per search of each model, not per search with the entry's error
    signature; switch to signature volume once error signatures are recorded on searches.
    """
    ordered = sorted(uses, key=lambda use: use.first_seen)
    for index, old in enumerate(ordered):
        if old.retrievals < MIN_SAMPLES or not old.searches:
            continue
        old_rate = old.retrievals / old.searches
        for new in ordered[index + 1 :]:
            # Silence means something only if the older rate predicts MIN_SAMPLES hits.
            if (
                new.searches >= MIN_SEARCHES
                and new.searches * old_rate >= MIN_SAMPLES
                and new.retrievals / new.searches <= old_rate * ABSORBED_RATIO
            ):
                return old.model, new.model
    return None
