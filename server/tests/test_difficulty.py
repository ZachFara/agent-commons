"""Difficulty per error signature (MIT-964): the estimator, abandoned checks, and their uses."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
import pytest

import factories
from commons.cli.main import main
from commons.domain.difficulty import Episode
from commons.domain.recoveries import Abandoned, CaptureConfig, detect_episodes
from commons.ranking.difficulty import (
    command_length_signal,
    difficulty,
    model_factors,
    restricted_mean,
)
from commons.service import corrections, hooks, reviews
from commons.service.ranking import rank
from commons.store import insights
from commons.store.tasks import start_task
from test_querying_paths import only_this_tests_rows, pushed
from test_recoveries import SUITE, Task

# ---------------------------------------------------------------- estimator


def test_the_restricted_mean_is_the_mean_without_censoring_and_more_with_it() -> None:
    assert restricted_mean([(2, True), (4, True)], 4) == 3
    # Censored at 4: still failing after 4 attempts, so the mean runs to the horizon.
    assert restricted_mean([(2, True), (4, False)], 6) == 4
    assert restricted_mean([(2, True), (4, False)], 6) > restricted_mean([(2, True), (4, True)], 6)
    assert restricted_mean([(3, False)], 5) == 5  # never solved: as hard as anything seen


def solved(
    signature: str, attempts: int, model: str = "opus", command_length: int | None = None
) -> Episode:
    return Episode(
        signature,
        model,
        attempts,
        solved=True,
        seconds=60.0 * attempts,
        command_length=command_length,
    )


def gave_up(signature: str, attempts: int, model: str = "opus") -> Episode:
    return Episode(signature, model, attempts, solved=False, seconds=60.0 * attempts)


def cycle(values: tuple[int, ...], count: int) -> list[int]:
    return [values[n % len(values)] for n in range(count)]


def test_a_known_ordering_comes_back_with_censoring() -> None:
    episodes = [solved("easy", n) for n in cycle((2, 2, 3), 20)]
    episodes += [solved("medium", n) for n in cycle((3, 4, 5), 20)]
    # Hard: the same solved attempts as medium, but half the agents gave up. Ignoring the
    # censoring would rank it with medium.
    episodes += [solved("hard", n) for n in cycle((3, 4, 5), 10)]
    episodes += [gave_up("hard", n) for n in cycle((4, 5, 6), 10)]

    ranked = difficulty(episodes)

    assert [d.signature for d in ranked] == ["hard", "medium", "easy"]
    hard = ranked[0]
    assert (hard.episodes, hard.solved) == (20, 10)
    assert hard.median_seconds_to_fix == 240  # over solved episodes only
    as_if_solved = difficulty([solved(e.signature, e.attempts) for e in episodes])
    assert [d.signature for d in as_if_solved][-1] == "easy"
    assert hard.mean_attempts > next(d for d in as_if_solved if d.signature == "hard").mean_attempts


def test_a_signature_seen_once_is_pulled_toward_the_mean() -> None:
    episodes = [solved(f"s{n}", a) for n in range(8) for a in cycle((2, 3, 4), 10)]
    episodes += [solved("once", 9)]
    episodes += [solved("often", 9) for _ in range(30)]

    ranked = {d.signature: d for d in difficulty(episodes)}

    once, often = ranked["once"], ranked["often"]
    assert once.mean_attempts == often.mean_attempts == 9
    assert often.difficulty > once.difficulty  # same raw mean, less evidence: shrunk more
    assert once.difficulty > ranked["s0"].difficulty  # still above the pack


def test_with_one_signature_or_no_spread_nothing_moves() -> None:
    assert difficulty([]) == []
    [only] = difficulty([solved("a", 3), solved("a", 5)])
    assert only.difficulty == only.mean_attempts == 4
    same = difficulty([solved("a", 3), solved("b", 3)])
    assert [d.difficulty for d in same] == [3, 3]


def test_a_cheap_model_needing_more_attempts_does_not_make_its_problems_look_harder() -> None:
    # Both models meet the same two problems; haiku needs twice the attempts on each.
    shared = [solved(s, n, "opus") for s, n in (("x", 2), ("y", 4)) for _ in range(5)]
    shared += [solved(s, n * 2, "haiku") for s, n in (("x", 2), ("y", 4)) for _ in range(5)]
    # Then each meets one more problem of the same true difficulty (3 attempts for opus).
    episodes = shared + [solved("opus-only", 3, "opus") for _ in range(5)]
    episodes += [solved("haiku-only", 6, "haiku") for _ in range(5)]

    factors = model_factors(episodes)
    ranked = {d.signature: d.difficulty for d in difficulty(episodes)}

    assert factors["haiku"] == pytest.approx(2 * factors["opus"])
    assert ranked["haiku-only"] == pytest.approx(ranked["opus-only"])
    few = model_factors([*episodes, solved("x", 50, "rare")])
    assert few["rare"] == 1  # below MIN_MODEL_EPISODES: taken as it is


def timed(attempts: int, seconds: float, length: int) -> Episode:
    return Episode("a", "opus", attempts, solved=True, seconds=seconds, command_length=length)


def test_command_length_is_tested_against_attempts_before_it_counts() -> None:
    assert command_length_signal([solved("a", 2, command_length=30)] * 9) == (9, None)
    # Time to fix follows attempts (plus noise) alone; every length meets every case.
    alone = [
        timed(attempts, 60.0 * attempts + noise, length)
        for attempts in range(2, 7)
        for noise in range(-3, 4)
        for length in (10, 40, 70)
    ]
    # Time to fix also grows with length at the same attempts: length adds something.
    tied = [
        timed(attempts, 60.0 * attempts + 10.0 * length, length)
        for attempts in range(2, 5)
        for length in range(5, 80, 5)
    ]

    tested, signal = command_length_signal(alone)
    assert tested == 105
    assert signal == pytest.approx(0, abs=1e-9)
    assert (command_length_signal(tied)[1] or 0) > 0.9
    flat = [solved("a", 2, command_length=30) for _ in range(12)]
    assert command_length_signal(flat) == (12, None)  # no variation: nothing to test


# ---------------------------------------------------------------- abandoned checks


def test_a_check_given_up_on_is_abandoned_at_its_attempts() -> None:
    task = Task().run(SUITE, 1, signature="sig").edit().run(SUITE, 1, signature="sig").prompt()

    found, abandoned = detect_episodes(task.events)

    assert found == []
    [one] = abandoned
    assert one == Abandoned("sig", 2, task.events[0].at, task.events[4].at, subagent=False)


def test_a_check_that_passes_or_was_tried_once_is_not_abandoned() -> None:
    fixed = Task().run(SUITE, 1, signature="sig").edit().run(SUITE, 1, signature="sig")
    fixed.edit().run(SUITE, 0)
    once = Task().run(SUITE, 1, signature="sig").edit()
    assert detect_episodes(fixed.events)[1] == []
    assert detect_episodes(once.events)[1] == []
    assert len(detect_episodes(once.events, CaptureConfig(min_failures=1))[1]) == 1


def test_a_check_that_passes_after_a_prompt_is_not_abandoned() -> None:
    task = Task().run(SUITE, 1, signature="sig").edit().run(SUITE, 1, signature="sig")
    task.prompt().edit().run(SUITE, 0)

    assert detect_episodes(task.events)[1] == []


def test_a_narrower_command_passing_after_a_prompt_fixes_the_signature_too() -> None:
    test_x = "tests/test_a.py::test_x"
    task = Task().run("pytest tests/test_a.py", 1, tests=((test_x,), ()), signature="sig")
    task.edit().run("pytest tests/test_a.py", 1, tests=((test_x,), ()), signature="sig")
    task.prompt().edit().run(f"pytest {test_x}", 0, tests=((), (test_x,)))

    assert detect_episodes(task.events)[1] == []


def test_a_check_past_the_window_that_passes_later_is_not_abandoned() -> None:
    task = Task().run(SUITE, 1, signature="sig").edit().run(SUITE, 1, signature="sig")
    task.at(200).run(SUITE, 1, signature="sig").edit().run(SUITE, 1, signature="sig")
    task.edit().run(SUITE, 0)

    found, abandoned = detect_episodes(task.events)

    assert len(found) == 1
    assert abandoned == []


def test_a_failed_test_the_runner_never_lists_as_passed_is_not_abandoned() -> None:
    failing = (("tests/test_a.py::test_x",), ())
    task = Task().run(SUITE, 1, tests=failing, signature="sig").edit()
    task.run(SUITE, 1, tests=failing, signature="sig").edit().run(SUITE, 0)

    found, abandoned = detect_episodes(task.events)

    assert len(found) == 1
    assert abandoned == []


def test_a_check_past_the_window_is_abandoned_and_one_signature_counts_once() -> None:
    failing = (("tests/test_a.py::test_x",), ())
    task = Task().run(SUITE, 1, tests=failing, signature="sig").edit()
    task.run(SUITE, 1, tests=failing, signature="sig").at(200).run(SUITE, 1, signature="other")

    _, abandoned = detect_episodes(task.events)

    # The test id, the command and the signature episodes are one abandoned check on "sig";
    # "other" failed once.
    assert [(a.error_signature, a.attempts) for a in abandoned] == [("sig", 2)]


def new_task(db: psycopg.Connection, reporter: uuid.UUID, session: str = "") -> uuid.UUID:
    task_id = start_task(db, session or str(uuid.uuid4()), reporter, None)
    assert task_id is not None
    return task_id


def store_events(db: psycopg.Connection, task_id: uuid.UUID, task: Task) -> None:
    for event in task.events:
        db.execute(
            "INSERT INTO task_events (task_id, kind, data, created_at) VALUES (%s, %s, %s, %s)",
            (task_id, event.kind, psycopg.types.json.Jsonb(dict(event.data)), event.at),
        )


ABANDONED = "SELECT error_signature_hash, attempts, excluded FROM abandoned_checks "
ABANDONED += "WHERE task_id = %s ORDER BY first_failed_at"


def test_stop_keeps_abandoned_checks_until_they_pass(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    session = str(uuid.uuid4())
    task_id = new_task(db, reporter, session)
    trying = Task().run(SUITE, 1, signature="sig").edit().run(SUITE, 1, signature="sig")
    store_events(db, task_id, trying)

    hooks.finish_turn(db, session, None, {})
    hooks.finish_turn(db, session, None, {})
    assert db.execute(ABANDONED, (task_id,)).fetchall() == [("sig", 2, False)]

    store_events(db, task_id, Task().at(10).edit().run(SUITE, 0))
    hooks.finish_turn(db, session, None, {})

    assert db.execute(ABANDONED, (task_id,)).fetchall() == []
    row = db.execute("SELECT attempts FROM recoveries WHERE task_id = %s", (task_id,))
    assert row.fetchall() == [(2,)]


def test_stop_deletes_an_abandoned_check_that_passes_after_a_prompt(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    session = str(uuid.uuid4())
    task_id = new_task(db, reporter, session)
    trying = Task().run(SUITE, 1, signature="sig").edit().run(SUITE, 1, signature="sig")
    store_events(db, task_id, trying.prompt())
    hooks.finish_turn(db, session, None, {})
    assert db.execute(ABANDONED, (task_id,)).fetchall() == [("sig", 2, False)]

    store_events(db, task_id, Task().at(10).edit().run(SUITE, 0))
    hooks.finish_turn(db, session, None, {})

    assert db.execute(ABANDONED, (task_id,)).fetchall() == []


def test_excluding_a_task_excludes_its_abandoned_checks(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    session = str(uuid.uuid4())
    task_id = new_task(db, reporter, session)
    task = Task().run(SUITE, 1, signature="sig").edit().run(SUITE, 1, signature="sig").edit()
    store_events(db, task_id, task.run(SUITE, 1, signature="sig"))
    hooks.finish_turn(db, session, None, {})

    corrections.exclude_task(db, task_id, reason="abandoned check", by="owner")
    hooks.finish_turn(db, session, None, {})  # a later Stop keeps the exclusion

    assert db.execute(ABANDONED, (task_id,)).fetchall() == [("sig", 3, True)]


# ---------------------------------------------------------------- uses


def recovery(db: psycopg.Connection, task_id: uuid.UUID, signature: str, attempts: int) -> None:
    """A recovery on `signature` that was failing when this transaction began, passing after."""
    db.execute(
        "INSERT INTO recoveries (task_id, check_kind, check_key_hash, matched_by, attempts, "
        "first_failed_at, passed_at, error_signature_hashes, command_length, flaky, searched, "
        "subagent, capture_status) VALUES (%s, 'test', %s, 'command_key', %s, "
        "now() - interval '1 minute', now() + interval '1 minute', %s, 20, false, false, "
        "false, 'pending')",
        (task_id, uuid.uuid4().hex, attempts, [signature]),
    )


def with_signature(
    db: psycopg.Connection, reporter: uuid.UUID, retrieval_id: uuid.UUID, signature: str
) -> uuid.UUID:
    """Give the push a signature and a task of its own; return the task."""
    task_id = new_task(db, reporter)
    db.execute(
        "UPDATE retrievals SET error_signature_hash = %s, task_id = %s WHERE id = %s",
        (signature, task_id, retrieval_id),
    )
    return task_id


def test_rank_stores_each_signatures_difficulty(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    hard, easy = f"hard-{uuid.uuid4().hex}", f"easy-{uuid.uuid4().hex}"
    for signature, attempts in ((hard, 5), (hard, 6), (easy, 2), (easy, 2)):
        recovery(db, new_task(db, reporter), signature, attempts)
    given_up = new_task(db, reporter)
    db.execute(
        "INSERT INTO abandoned_checks (task_id, error_signature_hash, attempts, first_failed_at, "
        "last_failed_at, subagent) VALUES (%s, %s, 7, now(), now(), false)",
        (given_up, hard),
    )

    rank(db)

    rows = db.execute(
        "SELECT error_signature_hash, episodes, solved, mean_attempts, difficulty "
        "FROM signature_difficulty WHERE error_signature_hash = ANY(%s) ORDER BY difficulty DESC",
        ([hard, easy],),
    ).fetchall()
    assert [row[:3] for row in rows] == [(hard, 3, 2), (easy, 2, 2)]
    assert rows[0][3] > 5.5  # censored at 7: harder than its solved mean


def test_the_review_queue_puts_the_hardest_signature_first(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    hard, easy = f"hard-{uuid.uuid4().hex}", f"easy-{uuid.uuid4().hex}"
    pending = {
        name: factories.entry(
            db, reporter, status="pending", error_signature_hash=signature, domains=[name]
        )
        for name, signature in (("old-none", None), ("easy", easy), ("hard", hard))
    }
    db.execute(
        "INSERT INTO signature_difficulty (error_signature_hash, computed_at, episodes, solved, "
        "mean_attempts, difficulty) VALUES (%s, now(), 3, 3, 9, 9), (%s, now(), 3, 3, 2, 2)",
        (hard, easy),
    )
    db.execute(
        "UPDATE entries SET created_at = now() - interval '1 day' WHERE id = %s",
        (pending["old-none"],),
    )

    order = [p.entry_id for p in reviews.pending(db) if p.entry_id in pending.values()]

    assert order == [pending["hard"], pending["easy"], pending["old-none"]]


def test_the_holdout_report_weights_attempts_saved_by_difficulty(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    only_this_tests_rows(db)
    db.execute("DELETE FROM signature_difficulty")
    db.execute(
        "INSERT INTO signature_difficulty (error_signature_hash, computed_at, episodes, solved, "
        "mean_attempts, difficulty) VALUES ('hard', now(), 9, 9, 3, 3), "
        "('easy', now(), 9, 9, 1, 1)"
    )
    # Held out on the hard signature: 4 attempts; injected: 2. Hard weighs 3 / mean 2.
    held = pushed(db, reporter, "failure", injected=False, tokens=1)
    recovery(db, with_signature(db, reporter, held, "hard"), "hard", 4)
    shown = pushed(db, reporter, "failure", injected=True, tokens=1)
    recovery(db, with_signature(db, reporter, shown, "hard"), "hard", 2)
    pushed(db, reporter, "install", injected=True, tokens=1)

    paths = {row["path"]: row for row in insights.path_report(db)}

    assert paths["failure"]["attempts_saved"] == (4 - 2) * 1.5
    assert paths["install"]["attempts_saved"] is None


@pytest.fixture
def cli_on_db(db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def test_connection() -> Iterator[psycopg.Connection]:
        yield db

    monkeypatch.setattr("commons.cli.main.connect", test_connection)


@pytest.mark.usefixtures("cli_on_db")
def test_commons_rank_reports_difficulty_and_the_command_length_test(
    db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    db.execute("UPDATE recoveries SET excluded = true")  # this test's own view of the store
    db.execute("UPDATE abandoned_checks SET excluded = true")

    assert main(["rank"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[1:] == [
        "difficulty for 0 error signatures",
        "command length: too few recoveries to test (0); not used",
    ]


def test_an_injected_push_fixed_on_the_next_run_counts_one_attempt(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    only_this_tests_rows(db)
    db.execute("DELETE FROM signature_difficulty")
    # Held out: 3 attempts. Injected: one passed on the next run (no recovery row, as it
    # failed once), one needed 4. Dropping the first would report 3 - 4 = -1.
    held = pushed(db, reporter, "failure", injected=False, tokens=1)
    recovery(db, with_signature(db, reporter, held, "sig"), "sig", 3)
    fixed = pushed(db, reporter, "failure", injected=True, tokens=1)
    task_id = with_signature(db, reporter, fixed, "sig")
    store_events(db, task_id, Task().run(SUITE, 1, signature="sig").edit().run(SUITE, 0))
    slow = pushed(db, reporter, "failure", injected=True, tokens=1)
    recovery(db, with_signature(db, reporter, slow, "sig"), "sig", 4)

    paths = {row["path"]: row for row in insights.path_report(db)}

    assert paths["failure"]["attempts_saved"] == 3 - (1 + 4) / 2
