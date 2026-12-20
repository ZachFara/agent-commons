"""The attribution comparison report (MIT-963): which cheap models agree with holdout and replay.

Per compared model, two agreements: with replay per retrieval (helpful, harmful or ignored on
the same retrieval) and with the holdout per entry (the model's majority direction on the
entry's shown retrievals against the holdout's effect direction). Self-reports and judges also
get a row per model family, split by whether it is the entry author's family, to expose
self-preference. Recommendations are advice; `used_for_credit` is Zach's to change.
"""

from collections import defaultdict
from dataclasses import dataclass, replace
from uuid import UUID

from commons.domain.agreement import (
    MIN_REPLAYS,
    Agreement,
    Recommendation,
    agreement,
    effect_direction,
    lowest,
    majority,
    recommend,
)
from commons.domain.judge import model_family
from commons.domain.outcomes import AttributionModel, VerdictResult
from commons.service.holdout import entry_comparisons
from commons.store.agreement import ComparedVerdict, compared_verdicts
from commons.store.connection import Connection

# Every model but the two references, in the design note's order (A, B, E, F, G, H).
COMPARED: tuple[AttributionModel, ...] = (
    "event_rule",
    "diff_check",
    "verifiable_self_report",
    "self_report",
    "llm_judge",
    "survival",
)
# Models whose verdict comes from a model that may favour its own family's entries.
BY_FAMILY: tuple[AttributionModel, ...] = ("verifiable_self_report", "self_report", "llm_judge")


@dataclass(frozen=True)
class ModelRow:
    """One model's agreement, or one of its families' (`family` set), and its recommendation."""

    model: str
    family: str | None
    replay: Agreement
    holdout: Agreement
    recommendation: Recommendation


def attribution_report(conn: Connection) -> list[ModelRow]:
    """Compare every model with replay and the holdout; a row per model, then its families."""
    directions = {
        UUID(entry): effect_direction(found.estimate)
        for entry, found in entry_comparisons(conn).items()
    }
    groups: dict[tuple[str, str | None], list[ComparedVerdict]] = {(m, None): [] for m in COMPARED}
    for verdict in compared_verdicts(conn):
        groups[verdict.attribution_model, None].append(verdict)
        if verdict.attribution_model in BY_FAMILY:
            family = model_family(verdict.verdict_model)
            whose = "author's" if family == model_family(verdict.author_model) else "other"
            groups.setdefault((verdict.attribution_model, f"{family} ({whose} family)"), []).append(
                verdict
            )
    rows = [
        _row(model, family, verdicts, directions)
        for (model, family), verdicts in sorted(
            groups.items(), key=lambda item: (COMPARED.index(item[0][0]), item[0][1] or "")
        )
    ]
    # A self-report or judge earns no more than its least trusted family with enough replays.
    capped = {
        model: lowest(
            row.recommendation
            for row in rows
            if row.model == model and row.family and row.replay.n >= MIN_REPLAYS
        )
        for model in BY_FAMILY
    }
    return [
        replace(row, recommendation=lowest((row.recommendation, capped[row.model])))
        if row.family is None and row.model in capped
        else row
        for row in rows
    ]


def _row(
    model: str,
    family: str | None,
    verdicts: list[ComparedVerdict],
    directions: dict[UUID, VerdictResult | None],
) -> ModelRow:
    replay = agreement((v.result, v.replay) for v in verdicts if v.replay is not None)
    by_entry: dict[UUID, list[str]] = defaultdict(list)
    for verdict in verdicts:
        by_entry[verdict.entry_id].append(verdict.result)
    pairs = ((majority(results), directions.get(entry)) for entry, results in by_entry.items())
    holdout = agreement((mine, theirs) for mine, theirs in pairs if mine and theirs)
    return ModelRow(model, family, replay, holdout, recommend(replay, holdout))
