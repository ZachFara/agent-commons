"""The randomized holdout (attribution model C, MIT-958): its per-retrieval check and estimate.

A push the holdout withheld is the counterfactual arm. Both arms are measured the same way,
from the task's test runs after the retrieval, and an entry's (or a path's) effect is the
success rate when shown minus the success rate when withheld.
"""

import hashlib
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime
from itertools import accumulate
from math import exp, lgamma, log, log1p

from commons.domain.outcomes import ObservedRun

HOLDOUT_VERSION = "holdout-v1"
BOOTSTRAP_DRAWS = 1000


@dataclass(frozen=True)
class HoldoutCheck:
    """What happened after one push, shown or withheld.

    `check_passed` is whether the task's last test run after it passed (None if none ran);
    `attempts_after` counts the runs after it up to and including the first pass.
    """

    check_passed: bool | None
    attempts_after: int
    tokens_after: int | None


def holdout_check(
    runs: list[ObservedRun], retrieved_at: datetime, tokens_after: int | None
) -> HoldoutCheck:
    """Measure one push from the task's test runs, the same way for both arms.

    shortcut: the check is any test run, not the cue's own command; use the same-check
    matcher (command keys) once pushes carry one.
    """
    after = [run for run in runs if run.at > retrieved_at]
    attempts = next((n for n, run in enumerate(after, 1) if run.exit_code == 0), len(after))
    passed = after[-1].exit_code == 0 if after else None
    return HoldoutCheck(passed, attempts, tokens_after)


@dataclass(frozen=True)
class Arm:
    """Pushes in one arm with a known check, and how many of them ended passing."""

    n: int
    successes: int

    def rate(self) -> float:
        """Share of the arm's pushes whose check passed."""
        return self.successes / self.n


@dataclass(frozen=True)
class Estimate:
    """Success rate when shown minus when withheld, with a 95% bootstrap interval."""

    effect: float
    low: float
    high: float


@dataclass(frozen=True)
class Comparison:
    """Both arms, and the estimate once each has at least the minimum n."""

    shown: Arm
    held_out: Arm
    estimate: Estimate | None


def compare(shown: Arm, held_out: Arm, min_n: int) -> Comparison:
    """Compare the arms; no estimate until both have `min_n` pushes with a known check.

    The interval is a parametric bootstrap: each arm's success count is redrawn from its
    binomial, which for pass/fail data is the same as resampling its pushes.
    """
    if min(shown.n, held_out.n) < max(min_n, 1):
        return Comparison(shown, held_out, None)
    # Uniforms from a hash of the counts, so the same data always shows the same interval.
    stream = hashlib.shake_256(f"{shown}{held_out}".encode()).digest(16 * BOOTSTRAP_DRAWS)
    uniforms = [int.from_bytes(stream[i : i + 8]) / 2**64 for i in range(0, len(stream), 8)]
    shown_cdf, held_cdf = _binomial_cdf(shown), _binomial_cdf(held_out)
    diffs = sorted(
        bisect_left(shown_cdf, a) / shown.n - bisect_left(held_cdf, b) / held_out.n
        for a, b in zip(uniforms[::2], uniforms[1::2], strict=True)
    )
    low, high = diffs[int(0.025 * BOOTSTRAP_DRAWS)], diffs[int(0.975 * BOOTSTRAP_DRAWS) - 1]
    return Comparison(shown, held_out, Estimate(shown.rate() - held_out.rate(), low, high))


def _binomial_cdf(arm: Arm) -> list[float]:
    """P(successes <= k) for k = 0..n, at the arm's observed rate (log space, so large n works)."""
    n, rate = arm.n, arm.rate()
    if rate in {0.0, 1.0}:
        return [1.0 - rate] * n + [1.0]
    logs = (
        lgamma(n + 1) - lgamma(k + 1) - lgamma(n - k + 1) + k * log(rate) + (n - k) * log1p(-rate)
        for k in range(n + 1)
    )
    cdf = list(accumulate(exp(value) for value in logs))
    cdf[-1] = 1.0  # rounding must not leave a uniform past the last count
    return cdf
