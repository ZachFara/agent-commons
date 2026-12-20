"""Difficulty per error signature (MIT-964; the design note's section 10). Pure: no I/O.

The measure is distinct attempts until success. An abandoned episode is censored: the problem
took at least its attempts. Each model's attempts are scaled by how many it needs overall
(cheap models need more), each signature's Kaplan-Meier restricted mean is taken over the
scaled attempts, and that mean is shrunk toward the global one (empirical Bayes), so a
signature seen once doesn't top the ranking.
"""

from collections import defaultdict
from collections.abc import Sequence
from math import sqrt
from statistics import StatisticsError, correlation, fmean, median, pvariance

from commons.domain.difficulty import Episode, SignatureDifficulty

MIN_MODEL_EPISODES = 5  # below this a model's attempts are taken as they are
MIN_PROXY_EPISODES = 10  # solved episodes before command length is tested at all

Times = list[tuple[float, bool]]  # (attempts, solved)


def restricted_mean(times: Sequence[tuple[float, bool]], horizon: float) -> float:
    """Area under the Kaplan-Meier curve of still-failing-after-t up to `horizon`.

    An episode censored at t is still at risk at t, as Kaplan-Meier has it.
    """
    survival, area, previous = 1.0, 0.0, 0.0
    for t in sorted({t for t, solved in times if solved and t <= horizon}):
        area += survival * (t - previous)
        at_risk = sum(1 for u, _ in times if u >= t)
        survival *= 1 - sum(1 for u, solved in times if solved and u == t) / at_risk
        previous = t
    return area + survival * (horizon - previous)


def model_factors(episodes: Sequence[Episode]) -> dict[str, float]:
    """Each model's restricted mean attempts over the global one; 1 below MIN_MODEL_EPISODES.

    shortcut: a marginal factor, confounded with the mix of signatures each model met; fit
    model and signature jointly once models share enough signatures to tell them apart.
    """
    horizon = max(e.attempts for e in episodes)
    overall = restricted_mean([(e.attempts, e.solved) for e in episodes], horizon)
    by_model: dict[str, Times] = defaultdict(list)
    for e in episodes:
        by_model[e.model].append((e.attempts, e.solved))
    return {
        model: restricted_mean(times, horizon) / overall
        if len(times) >= MIN_MODEL_EPISODES
        else 1.0
        for model, times in by_model.items()
    }


def difficulty(episodes: Sequence[Episode]) -> list[SignatureDifficulty]:
    """Every signature's difficulty, hardest first."""
    if not episodes:
        return []
    factors = model_factors(episodes)
    groups: dict[str, Times] = defaultdict(list)
    for e in episodes:
        groups[e.signature].append((e.attempts / factors[e.model], e.solved))
    every = [time for times in groups.values() for time in times]
    horizon = max(t for t, _ in every)
    overall = restricted_mean(every, horizon)
    means = {signature: restricted_mean(times, horizon) for signature, times in groups.items()}
    # shortcut: the spreads treat censored attempts as solved; a censoring-aware variance
    # (Greenwood) would shrink signatures with many abandoned episodes a little less.
    within = _pooled_variance(list(groups.values()))
    noise = {signature: within / len(times) for signature, times in groups.items()}
    between = 0.0
    if len(groups) > 1:
        between = max(0.0, pvariance(means.values()) - fmean(noise.values()))
    found = []
    for signature, times in groups.items():
        spread = noise[signature] + between
        shrunk = means[signature]
        if spread:
            shrunk = (between * means[signature] + noise[signature] * overall) / spread
        seconds = [e.seconds for e in episodes if e.signature == signature and e.solved]
        found.append(
            SignatureDifficulty(
                signature=signature,
                episodes=len(times),
                solved=sum(solved for _, solved in times),
                mean_attempts=means[signature],
                difficulty=shrunk,
                median_seconds_to_fix=median(seconds) if seconds else None,
            )
        )
    return sorted(found, key=lambda d: (-d.difficulty, d.signature))


def _pooled_variance(groups: list[Times]) -> float:
    """Variance of attempts around each group's own mean, pooled over the groups."""
    count = sum(len(times) for times in groups)
    if count <= len(groups):
        return 0.0
    squares = 0.0
    for times in groups:
        mean = fmean(t for t, _ in times)
        squares += sum((t - mean) ** 2 for t, _ in times)
    return squares / (count - len(groups))


def command_length_signal(episodes: Sequence[Episode]) -> tuple[int, float | None]:
    """(solved episodes with a length, command length's partial correlation with time to fix).

    The correlation holds attempts fixed; it is None below MIN_PROXY_EPISODES or with no
    variation. Command length is a weak proxy (note section 10): near zero, it adds nothing
    over attempts, and difficulty leaves it out either way until this says otherwise on real
    data.
    """
    rows = [
        (float(e.command_length), e.seconds, float(e.attempts))
        for e in episodes
        if e.solved and e.command_length is not None
    ]
    if len(rows) < MIN_PROXY_EPISODES:
        return len(rows), None
    length, seconds, attempts = zip(*rows, strict=True)
    try:
        r_ls, r_la, r_sa = (
            correlation(length, seconds),
            correlation(length, attempts),
            correlation(seconds, attempts),
        )
    except StatisticsError:  # a column with no variation: nothing to test
        return len(rows), None
    if abs(r_la) == 1 or abs(r_sa) == 1:
        return len(rows), None
    return len(rows), (r_ls - r_la * r_sa) / sqrt((1 - r_la**2) * (1 - r_sa**2))
