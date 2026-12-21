import pytest

from commons.domain.outcomes import OutcomeSample
from commons.ranking.score import score


def sample(
    *,
    success: bool = True,
    use: float = 1.0,
    age_days: float = 1.0,
) -> OutcomeSample:
    return OutcomeSample(success, use, age_days)


@pytest.mark.parametrize(
    ("samples", "expected"),
    [
        ([], 0.5),
        ([sample()], 2 / 3),  # (1 + 1) / (2 + 1)
        ([sample(success=False)], 1 / 3),
        ([sample(use=0.5)], 1.5 / 2.5),
        ([sample(age_days=90)], 2 / 3),
        ([sample(age_days=180)], 1.5 / 2.5),  # one half-life past 90 days
        ([sample(use=0.0)], 0.5),
        ([sample(), sample(), sample(success=False)], 3 / 5),
    ],
)
def test_score(samples: list[OutcomeSample], expected: float) -> None:
    assert score(samples) == pytest.approx(expected)
