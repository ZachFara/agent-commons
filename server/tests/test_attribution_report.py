"""The attribution comparison report (MIT-963), on synthetic verdicts with known agreement."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
import pytest
from starlette.testclient import TestClient

import factories
from commons.cli.main import main
from commons.domain.agreement import Agreement, agreement, effect_direction, majority, recommend
from commons.domain.holdout import Estimate, HoldoutCheck
from commons.service import holdout
from commons.service.agreement import ModelRow, attribution_report
from commons.store.connection import Connection
from commons.store.models import model_id
from commons.store.outcomes import save_holdout_check
from commons.web import app as web

# ---------------------------------------------------------------- the arithmetic


def test_kappa_matches_a_worked_example() -> None:
    # 70% observed agreement, 50% by chance: kappa (0.7 - 0.5) / (1 - 0.5) = 0.4.
    found = Agreement(
        {
            ("helpful", "helpful"): 20,
            ("helpful", "harmful"): 5,
            ("harmful", "helpful"): 10,
            ("harmful", "harmful"): 15,
        }
    )
    assert found.n == 50
    assert found.kappa() == pytest.approx(0.4)
    assert agreement([("helpful", "helpful"), ("harmful", "harmful")]).kappa() == 1
    assert agreement([("helpful", "helpful")] * 3).kappa() is None  # one label throughout
    assert Agreement().kappa() is None


def test_the_rule_needs_both_references_for_credit_and_no_contradiction_for_a_tiebreaker() -> None:
    perfect = agreement([("helpful", "helpful"), ("harmful", "harmful")] * 25)
    strong = Agreement(
        {("helpful", "helpful"): 20, ("harmful", "harmful"): 20, ("helpful", "harmful"): 10}
    )
    chance = agreement([("helpful", "helpful"), ("helpful", "harmful")] * 25)
    few = agreement([("helpful", "helpful"), ("harmful", "harmful")] * 5)

    assert recommend(perfect, agreement([("helpful", "helpful"), ("harmful", "harmful")] * 10)) == (
        "credit"
    )
    assert recommend(perfect, few) == "tiebreaker"  # the holdout has too few entries yet
    assert strong.kappa() == pytest.approx(0.32 / 0.52)  # above 0.6, but no holdout yet
    assert recommend(strong, Agreement()) == "tiebreaker"
    assert recommend(perfect, chance) == "keep off"  # the holdout contradicts it
    one_label = agreement([("helpful", "helpful")] * 20)
    assert one_label.kappa() is None
    assert recommend(perfect, one_label) == "tiebreaker"  # an undefined kappa is no contradiction
    assert recommend(chance, perfect) == "keep off"
    assert recommend(few, perfect) == "keep off"  # too few replays


def test_directions_need_a_clear_effect_or_a_clear_majority() -> None:
    assert effect_direction(Estimate(0.3, 0.1, 0.5)) == "helpful"
    assert effect_direction(Estimate(-0.3, -0.5, -0.1)) == "harmful"
    assert effect_direction(Estimate(0.1, -0.1, 0.3)) is None
    assert effect_direction(None) is None
    assert majority(["helpful", "helpful", "harmful", "ignored"]) == "helpful"
    assert majority(["harmful", "ignored", "ignored"]) == "harmful"
    assert majority(["helpful", "harmful"]) is None


# ---------------------------------------------------------------- synthetic verdicts


def retrieval(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    entry_id: uuid.UUID,
    *,
    model: str = "claude-opus-5-5",
    shown: bool = True,
) -> uuid.UUID:
    return factories.insert(
        db,
        "retrievals",
        {
            "entry_id": entry_id,
            "reporter_id": reporter,
            "model_id": model_id(db, model),
            "task_id": uuid.uuid4(),
            "query": "q",
            "rank_position": 1,
            "score_at_retrieval": 0.5,
            "path": "install",
            "injected": shown,
            "holdout_rate": 0.15,
        },
    )


def verdict(
    db: psycopg.Connection,
    retrieval_id: uuid.UUID,
    model: str,
    result: str,
    evidence: dict[str, object] | None = None,
) -> None:
    factories.insert(
        db,
        "attribution_verdicts",
        {
            "retrieval_id": retrieval_id,
            "attribution_model": model,
            "model_version": "test",
            "result": result,
            "evidence": evidence or {},
        },
    )


def judged(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    entry_id: uuid.UUID,
    cases: list[tuple[str, str, str]],
    agent: str = "claude-opus-5-5",
) -> None:
    """Insert, per (model, its result, replay's result), a shown retrieval with both verdicts."""
    for model, mine, theirs in cases:
        retrieval_id = retrieval(db, reporter, entry_id, model=agent)
        verdict(db, retrieval_id, model, mine, {"judge_model": "gpt-5"})
        verdict(db, retrieval_id, "replay", theirs)


@pytest.fixture
def only_these(db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop every other test's verdicts inside this test's transaction; small holdout arms."""
    db.execute("DELETE FROM attribution_verdicts")
    monkeypatch.setenv(holdout.MIN_N_SETTING, "5")


def by_name(rows: list[ModelRow]) -> dict[str, ModelRow]:
    return {row.model if row.family is None else f"{row.model}/{row.family}": row for row in rows}


@pytest.mark.usefixtures("only_these")
def test_agreement_with_replay_is_counted_per_retrieval(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    entry_id = factories.entry(db, reporter)
    judged(
        db,
        reporter,
        entry_id,
        [("event_rule", "helpful", "helpful")] * 30
        + [("event_rule", "harmful", "harmful")] * 15
        + [("event_rule", "ignored", "ignored")] * 10
        + [("event_rule", "helpful", "ignored")] * 5,
    )
    # Undecided verdicts and held-out retrievals are no cases.
    verdict(db, retrieval(db, reporter, entry_id), "event_rule", "unknown")
    held_out = retrieval(db, reporter, entry_id, shown=False)
    verdict(db, held_out, "event_rule", "helpful")
    verdict(db, held_out, "replay", "helpful")

    rows = by_name(attribution_report(db))

    found = rows["event_rule"]
    assert found.replay.n == 60
    assert found.replay.pairs[("helpful", "ignored")] == 5
    chance = (35 * 30 + 15 * 15 + 10 * 15) / 60**2
    assert found.replay.kappa() == pytest.approx((55 / 60 - chance) / (1 - chance))
    assert found.holdout.n == 0
    assert found.recommendation == "tiebreaker"  # no credit before the holdout has 20 entries
    assert set(rows) >= {
        "diff_check",
        "verifiable_self_report",
        "self_report",
        "llm_judge",
        "survival",
    }
    assert rows["survival"].replay.n == 0
    assert rows["survival"].recommendation == "keep off"


@pytest.mark.usefixtures("only_these")
def test_agreement_with_the_holdout_is_counted_per_entry(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    helps, hurts, unclear = (factories.entry(db, reporter, symptom=f"s{n}") for n in range(3))
    for entry_id, shown_passed, held_passed in ((helps, 10, 0), (hurts, 0, 10), (unclear, 5, 5)):
        for shown, passed in ((True, shown_passed), (False, held_passed)):
            for i in range(10):
                pushed = retrieval(db, reporter, entry_id, shown=shown)
                save_holdout_check(db, pushed, HoldoutCheck(i < passed, 1, None))
                if shown and i < 2:
                    verdict(db, pushed, "event_rule", "helpful")

    found = by_name(attribution_report(db))["event_rule"]

    # helps: helpful against helpful; hurts: helpful against harmful; unclear has no direction.
    assert found.holdout.pairs == {("helpful", "helpful"): 1, ("helpful", "harmful"): 1}
    assert found.replay.n == 0


@pytest.mark.usefixtures("only_these")
def test_self_reports_and_judges_get_a_row_per_family_and_the_weakest_caps_them(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    entry_id = factories.entry(db, reporter)  # written by claude-opus-5-5
    agree = [("self_report", "helpful", "helpful"), ("self_report", "harmful", "harmful")] * 25
    always_helpful = [
        ("self_report", "helpful", "helpful"),
        ("self_report", "helpful", "harmful"),
    ] * 25
    judged(db, reporter, entry_id, agree, agent="claude-sonnet-5")
    judged(db, reporter, entry_id, always_helpful, agent="gpt-5")
    judged(db, reporter, entry_id, [("llm_judge", "helpful", "helpful")])

    rows = by_name(attribution_report(db))

    own = rows["self_report/anthropic (author's family)"]
    other = rows["self_report/openai (other family)"]
    assert (own.replay.n, own.replay.kappa(), own.recommendation) == (50, 1, "tiebreaker")
    assert (other.replay.n, other.replay.kappa(), other.recommendation) == (50, 0, "keep off")
    overall = rows["self_report"]
    assert overall.replay.kappa() == pytest.approx(0.5)  # a tiebreaker on its own
    assert overall.recommendation == "keep off"
    assert rows["llm_judge/openai (other family)"].replay.n == 1  # the judge's own family
    assert "event_rule/anthropic (author's family)" not in rows


# ---------------------------------------------------------------- where it shows


@pytest.fixture
def on_db(db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """Run the CLI and the dashboard on the test's rolled-back connection."""

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    monkeypatch.setattr("commons.cli.main.connect", test_connection)
    return TestClient(web.build_app(test_connection), base_url="http://127.0.0.1:8765")


@pytest.mark.usefixtures("only_these")
def test_the_cli_and_the_dashboard_show_matrices_kappa_and_recommendations(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    on_db: TestClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry_id = factories.entry(db, reporter)
    judged(
        db,
        reporter,
        entry_id,
        [("diff_check", "helpful", "helpful"), ("diff_check", "harmful", "harmful")] * 25
        + [("diff_check", "ignored", "harmful")] * 5,
    )

    assert main(["report", "attribution"]) == 0
    out = capsys.readouterr().out
    page = on_db.get("/attribution").text

    assert "nothing here changes used_for_credit" in out
    assert "diff_check: tiebreaker\n  against replay: 55 retrievals, kappa 0.83\n" in out
    assert "    ignored                   0        5        0\n" in out
    assert "against holdout: 0 entries, kappa n/a" in out
    assert "survival: keep off" in out
    assert "<title>Attribution · Agent Commons</title>" in page
    assert '<tr data-model="diff_check">' in page
    assert '<td class="num">55</td><td class="num">0.83</td>' in page
    assert main(["report", "attribution", "--json"]) == 1
