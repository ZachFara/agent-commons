"""Decay and absorption rules (DESIGN.md §7 "v1", note section 9, MIT-965). Pure: no I/O."""

from collections import defaultdict
from collections.abc import Sequence
from statistics import fmean

from commons.domain.decay import ModelUse, VersionOutcome
from commons.domain.search import major_minor

WEEKS = 8  # the trend window
DORMANT_DAYS = 60
DROP = 0.3  # a rate fall this large counts as falling
MIN_SAMPLES = 3  # outcomes on each side of a version, or an older model's retrievals
MIN_SEARCHES = 20  # a newer model's searches before its silence means anything
STILL_USED = 0.5  # stale by snapshots needs the used rate to hold at least this high
ABSORBED_RATIO = 0.5  # a newer model hitting the entry at most this share of an older one's rate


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


def version_drop(outcomes: Sequence[VersionOutcome]) -> tuple[str, str, float, float] | None:
    """(library, first version, rate before, rate after) where the helpful rate fell most.

    Versions compare by major.minor. A cut counts when each side has MIN_SAMPLES outcomes and
    the rate falls by DROP or more; None if no cut does.
    """
    by_library: dict[str, list[tuple[tuple[int, int], bool]]] = defaultdict(list)
    for outcome in outcomes:
        version = major_minor(outcome.version)
        if version is not None:
            by_library[outcome.library.lower()].append(
                ((version[0], version[1] or 0), outcome.success)
            )
    best: tuple[str, str, float, float] | None = None
    for library, rows in sorted(by_library.items()):
        for cut in sorted({version for version, _ in rows}):
            before = [success for version, success in rows if version < cut]
            after = [success for version, success in rows if version >= cut]
            if min(len(before), len(after)) < MIN_SAMPLES:
                continue
            rate_before, rate_after = fmean(before), fmean(after)
            if rate_before - rate_after >= DROP and (
                best is None or rate_before - rate_after > best[2] - best[3]
            ):
                best = (library, f"{cut[0]}.{cut[1]}", rate_before, rate_after)
    return best


def success_fell(
    snapshots: Sequence[tuple[float | None, float | None]],
) -> tuple[float, float] | None:
    """(peak, latest) success rate when the latest used rate holds but success fell by DROP.

    `snapshots` are (used_rate, success_rate), oldest first (DESIGN.md §7: still used, no
    longer working, is going stale).
    """
    if not snapshots:
        return None
    used, latest = snapshots[-1]
    if used is None or latest is None or used < STILL_USED:
        return None
    peak = max(rate for _, rate in snapshots if rate is not None)
    return (peak, latest) if peak - latest >= DROP else None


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
            if new.searches >= MIN_SEARCHES and new.retrievals / new.searches <= (
                old_rate * ABSORBED_RATIO
            ):
                return old.model, new.model
    return None
