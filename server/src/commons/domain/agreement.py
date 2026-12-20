"""How far each attribution model agrees with the holdout and with replay (MIT-963).

Cheap models earn a role in credits only by agreeing with the causal ones (design note §16
"Comparing the models"). Agreement is Cohen's kappa over the cases both judged. The rule that
turns it into a recommendation is in decision 2026-12-19-MIT-941-layered-attribution; it is
advice only, and nothing here changes `used_for_credit`.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from commons.domain.holdout import Estimate
from commons.domain.outcomes import VerdictResult

# Ordered from least to most trust.
Recommendation = Literal["keep off", "tiebreaker", "credit"]
RECOMMENDATIONS: tuple[Recommendation, ...] = ("keep off", "tiebreaker", "credit")

CREDIT_KAPPA = 0.6
TIEBREAKER_KAPPA = 0.4
MIN_REPLAYS = 50  # retrievals a model and replay both decided
MIN_ENTRIES = 20  # entries with both a holdout direction and the model's

# What replay and the compared models can say once decided; the holdout says only the first two.
LABELS: tuple[VerdictResult, ...] = ("helpful", "harmful", "ignored")


@dataclass(frozen=True)
class Agreement:
    """A model's labels against a reference's on the same cases: (model, reference) -> cases."""

    pairs: dict[tuple[VerdictResult, VerdictResult], int] = field(default_factory=dict)

    @property
    def n(self) -> int:
        """Cases both judged."""
        return sum(self.pairs.values())

    def kappa(self) -> float | None:
        """Cohen's kappa; None with no cases, or when both gave one same label throughout."""
        if not self.n:
            return None
        observed = sum(count for (mine, theirs), count in self.pairs.items() if mine == theirs)
        mine_totals: Counter[VerdictResult] = Counter()
        their_totals: Counter[VerdictResult] = Counter()
        for (mine, theirs), count in self.pairs.items():
            mine_totals[mine] += count
            their_totals[theirs] += count
        expected = (
            sum(mine_totals[label] * their_totals[label] for label in mine_totals) / self.n**2
        )
        if expected >= 1:
            return None
        return (observed / self.n - expected) / (1 - expected)

    def meets(self, kappa: float, min_n: int) -> bool:
        """Whether it has at least `min_n` cases and at least that kappa."""
        found = self.kappa()
        return self.n >= min_n and found is not None and found >= kappa


def agreement(pairs: Iterable[tuple[VerdictResult, VerdictResult]]) -> Agreement:
    """Count (model, reference) label pairs."""
    return Agreement(dict(Counter(pairs)))


def recommend(replay: Agreement, holdout: Agreement) -> Recommendation:
    """Turn agreement into a role, by the rule in the layered-attribution record."""
    if replay.meets(CREDIT_KAPPA, MIN_REPLAYS) and holdout.meets(CREDIT_KAPPA, MIN_ENTRIES):
        return "credit"
    # An undefined kappa (one label throughout on both sides) is not below the bar.
    found = holdout.kappa()
    contradicted = holdout.n >= MIN_ENTRIES and found is not None and found < TIEBREAKER_KAPPA
    if replay.meets(TIEBREAKER_KAPPA, MIN_REPLAYS) and not contradicted:
        return "tiebreaker"
    return "keep off"


def lowest(found: Iterable[Recommendation]) -> Recommendation:
    """Return the least trusting recommendation ("credit" when there are none)."""
    return min(found, key=RECOMMENDATIONS.index, default="credit")


def effect_direction(estimate: Estimate | None) -> VerdictResult | None:
    """Return the holdout's direction for an entry, only when its interval leaves out zero."""
    if estimate is None or estimate.low <= 0 <= estimate.high:
        return None
    return "helpful" if estimate.low > 0 else "harmful"


def majority(results: Iterable[str]) -> VerdictResult | None:
    """Return what a model said more often of an entry, helpful or harmful; None on a tie."""
    counts = Counter(results)
    if counts["helpful"] == counts["harmful"]:
        return None
    return "helpful" if counts["helpful"] > counts["harmful"] else "harmful"
