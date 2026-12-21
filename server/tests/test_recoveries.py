"""The recovery detector over synthetic task events (MIT-945)."""

from datetime import UTC, datetime, timedelta

import pytest

from commons.domain import matcher
from commons.domain.errors import InvalidInputError
from commons.domain.recoveries import (
    CaptureConfig,
    Recovery,
    RecoveryCounts,
    TaskEvent,
    capture_config,
    detect_episodes,
)


def detect_recoveries(
    events: list[TaskEvent], config: CaptureConfig | None = None
) -> list[Recovery]:
    return detect_episodes(events, config)[0]


T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
SUITE = "pytest tests/test_billing.py"


class Task:
    """A task's events in order, one minute apart unless told otherwise."""

    def __init__(self) -> None:
        self.events: list[TaskEvent] = []
        self.minute = 0

    def _at(self) -> datetime:
        self.minute += 1
        return T0 + timedelta(minutes=self.minute)

    def at(self, minute: int) -> "Task":
        """Put the next event at this minute."""
        self.minute = minute - 1
        return self

    def run(
        self,
        key: str,
        exit_code: int | None,
        *,
        tests: tuple[tuple[str, ...], tuple[str, ...]] = ((), ()),
        signature: str | None = None,
        agent: str | None = None,
        description: str | None = None,
    ) -> "Task":
        at = self._at()
        failed, passed = tests
        stamp = at.isoformat()
        is_test = key.startswith(("pytest", "npm test"))
        command: dict[str, object] = {
            "key": key,
            "key_version": 1,
            "exit_code": exit_code,
            "is_test": is_test,
            "at": stamp,
        }
        if agent:
            command["agent_id"] = agent
        if description:
            command["description_words"] = matcher.description_words(description, b"k")
        if is_test and exit_code is not None:
            test: dict[str, object] = {"command": key, "exit_code": exit_code, "at": stamp}
            if failed or passed:
                test |= {"failed_tests": list(failed), "passed_tests": list(passed)}
            if signature:
                test["error_signature"] = {"hash": signature}
            self.events.append(TaskEvent("test_run", at, test))
        self.events.append(TaskEvent("command_run", at, command))
        return self

    def edit(self, path: str = "a" * 64, *, agent: str | None = None) -> "Task":
        data: dict[str, object] = {"path_sha256": path, "content_sha256": "c" * 64}
        if agent:
            data["agent_id"] = agent
        self.events.append(TaskEvent("file_change", self._at(), data))
        return self

    def prompt(self) -> "Task":
        self.events.append(TaskEvent("prompt", self._at()))
        return self

    def search(self) -> "Task":
        self.events.append(TaskEvent("search", self._at()))
        return self


def test_interleaved_commands_still_form_one_recovery() -> None:
    task = (
        Task()
        .run(SUITE, 1)
        .run("grep -n refund src/billing.py", 1)  # no match: not a failing check
        .run("cat src/billing.py", 0)
        .edit()
        .run(SUITE, 1)
        .run("grep -rn refund src", 0)
        .edit()
        .run(SUITE, 0)
    )
    [found] = detect_recoveries(task.events)
    assert (found.check_kind, found.check_key, found.matched_by) == ("test", SUITE, "command_key")
    assert found.attempts == 2
    assert not found.flaky
    assert found.first_failed_at == T0 + timedelta(minutes=1)
    assert found.passed_at == T0 + timedelta(minutes=8)
    assert found.command_length == len(SUITE)
    assert found.files == {"a" * 64}


def test_two_different_failing_checks_close_in_time_are_two_episodes() -> None:
    task = Task()
    task.run(SUITE, 1).run("npm run build", 2).edit("b" * 64)
    task.run(SUITE, 1).run("npm run build", 2).edit("d" * 64)
    task.run("npm run build", 0).run(SUITE, 0)
    found = detect_recoveries(task.events)
    assert [(r.check_key, r.check_kind) for r in found] == [
        ("npm run build", "command"),
        (SUITE, "test"),
    ]
    assert all(r.attempts == 2 for r in found)


def test_reruns_without_edits_do_not_add_attempts() -> None:
    task = Task().run(SUITE, 1).run(SUITE, 1).run(SUITE, 1).edit().run(SUITE, 0)
    assert detect_recoveries(task.events) == []
    [found] = detect_recoveries(task.events, CaptureConfig(min_failures=1))
    assert found.attempts == 1


def test_a_pass_with_no_change_since_the_last_failure_is_flaky() -> None:
    task = Task().run(SUITE, 1).edit().run(SUITE, 1).run(SUITE, 0)
    [found] = detect_recoveries(task.events)
    assert found.flaky
    assert found.attempts == 2


def test_one_failure_fixed_in_one_edit_is_not_a_recovery() -> None:
    assert detect_recoveries(Task().run(SUITE, 1).edit().run(SUITE, 0).events) == []


def test_subagents_are_tracked_apart_from_the_main_agent() -> None:
    task = Task()
    task.run(SUITE, 1).edit(agent="sub1").run(SUITE, 1, agent="sub1")
    task.run(SUITE, 1).edit(agent="sub1").run(SUITE, 1, agent="sub1")
    task.edit(agent="sub1").run(SUITE, 0, agent="sub1")
    task.run(SUITE, 0)
    sub, main = detect_recoveries(task.events)
    assert (sub.subagent, sub.flaky, sub.attempts) == (True, False, 2)
    assert (main.subagent, main.flaky) == (False, True)  # the subagent's edits aren't its own


def test_a_user_prompt_splits_episodes() -> None:
    task = Task().run(SUITE, 1).edit().prompt().run(SUITE, 1).edit().run(SUITE, 0)
    assert detect_recoveries(task.events) == []


def test_episodes_longer_than_the_window_are_dropped() -> None:
    task = Task().at(0).run(SUITE, 1).edit().at(30).run(SUITE, 1).edit().at(90).run(SUITE, 0)
    assert detect_recoveries(task.events, CaptureConfig(window_minutes=60)) == []
    assert len(detect_recoveries(task.events, CaptureConfig(window_minutes=120))) == 1


def test_the_same_test_id_matches_across_different_commands() -> None:
    test = "sha256:" + "1" * 64
    task = Task().run("pytest", 1, tests=((test,), ("sha256:" + "2" * 64,))).edit()
    task.run("pytest tests/test_billing.py::test_refund", 1, tests=((test,), ())).edit()
    task.run("pytest tests/test_billing.py::test_refund -x", 0, tests=((), (test,)))
    [found] = detect_recoveries(task.events)
    assert (found.matched_by, found.check_key, found.attempts) == ("test_id", test, 2)


def test_tests_that_fail_and_pass_together_are_one_recovery() -> None:
    a, b = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    task = Task().run(SUITE, 1, tests=((a, b), ())).edit().run(SUITE, 1, tests=((a, b), ()))
    task.edit().run(SUITE, 0, tests=((), (a, b)))
    [found] = detect_recoveries(task.events)
    assert (found.matched_by, found.check_key) == ("test_id", f"{a}\n{b}")


def test_the_same_error_signature_matches_across_command_keys() -> None:
    task = Task().run(SUITE, 1, signature="5" * 16).edit()
    task.run("pytest", 1, signature="5" * 16).edit()
    task.run(SUITE, 0)
    [found] = detect_recoveries(task.events)
    assert (found.matched_by, found.check_key, found.attempts) == ("error_signature", "5" * 16, 2)
    assert found.error_signatures == {"5" * 16}


def test_a_signature_closes_with_the_check_that_failed_in_the_same_runs() -> None:
    """One fix: the test id recovers, and the signature its runs shared doesn't recover again."""
    test = "sha256:" + "1" * 64
    task = Task().run(SUITE, 1, tests=((test,), ()), signature="5" * 16).edit()
    task.run("pytest -k refund", 1, tests=((test,), ()), signature="5" * 16).edit()
    task.run("pytest -k refund or tax", 0, tests=((), (test,)))
    task.run(SUITE, 0)
    [found] = detect_recoveries(task.events)
    assert found.matched_by == "test_id"
    assert found.error_signatures == {"5" * 16}


def test_a_narrower_test_command_closes_the_full_commands_episode() -> None:
    """One fix: passing one test, then the full command, is one recovery, not two."""
    test = "tests/test_a.py::test_x"
    task = Task().run("pytest tests/test_a.py", 1, tests=((test,), ())).edit()
    task.run("pytest tests/test_a.py", 1, tests=((test,), ())).edit()
    task.run("pytest tests/test_a.py::test_x", 0, tests=((), (test,)))
    task.run("pytest tests/test_a.py", 0, tests=((), (test,)))
    [found] = detect_recoveries(task.events)
    assert (found.matched_by, found.check_key, found.attempts) == ("test_id", test, 2)
    assert not found.flaky


def test_the_most_reliable_match_names_the_row() -> None:
    task = Task().run(SUITE, 1, signature="5" * 16).edit().run(SUITE, 1, signature="5" * 16)
    task.edit().run(SUITE, 0)
    [found] = detect_recoveries(task.events)
    assert found.matched_by == "command_key"
    assert found.error_signatures == {"5" * 16}


def test_unknown_exit_codes_are_not_failures() -> None:
    task = Task().run(SUITE, None).edit().run(SUITE, 1).edit().run(SUITE, 0)
    assert detect_recoveries(task.events) == []


def test_searched_means_a_search_while_the_check_was_failing() -> None:
    before = Task().search().run(SUITE, 1).edit().run(SUITE, 1).edit().run(SUITE, 0)
    during = Task().run(SUITE, 1).search().edit().run(SUITE, 1).edit().run(SUITE, 0)
    assert not detect_recoveries(before.events)[0].searched
    assert detect_recoveries(during.events)[0].searched


def test_capture_config_reads_the_config_section() -> None:
    assert capture_config(None) == CaptureConfig()
    assert capture_config({"min_failures": 3, "enabled": False}) == CaptureConfig(
        enabled=False, min_failures=3
    )
    bad: object
    off = capture_config({"match_description": False})
    assert off == CaptureConfig(match_description=False)
    assert off.detection()["match_description"] is False  # a hosted server detects the same way
    assert "match_description" not in CaptureConfig().detection()
    for bad in (
        {"min_failures": 0},
        {"window_minutes": True},
        {"enabled": "yes"},
        {"match_description": "no"},
        {"x": 1},
        [],
    ):
        with pytest.raises(InvalidInputError):
            capture_config(bad)


def test_recovery_counts_give_shares_only_when_there_is_something_to_share() -> None:
    assert RecoveryCounts(0, 0, 0).flaky_share() is None
    assert RecoveryCounts(0, 0, 0).searched_share() is None
    assert RecoveryCounts(3, 1, 1).flaky_share() == 0.25


REWRITTEN = f"{SUITE} -x --lf"  # the same check in other words: a different command key


def test_a_rewritten_retry_needs_the_learned_matcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exact keys split it in two; the matcher (MIT-946) joins it above its threshold."""
    task = Task().run(SUITE, 1).edit().run(REWRITTEN, 1).edit().run(REWRITTEN, 0)
    [found] = detect_recoveries(task.events)
    assert (found.check_key, found.matched_by, found.attempts) == (SUITE, "classifier", 2)
    assert found.matcher_version == matcher.MATCHER_VERSION
    assert not found.flaky

    monkeypatch.setattr(matcher, "THRESHOLD", None)  # off: two episodes, neither recovered
    assert detect_recoveries(task.events) == []


def test_a_pass_of_the_failing_key_stays_an_exact_match(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(matcher, "THRESHOLD", 0.0)  # it would match anything
    task = Task().run(SUITE, 1).edit().run(SUITE, 1).edit().run(SUITE, 0)
    found = detect_recoveries(task.events)
    assert [(r.check_key, r.matched_by, r.matcher_version) for r in found] == [
        (SUITE, "command_key", None)
    ]


def test_a_rewritten_failure_makes_the_original_pass_a_classifier_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The classifier supplied an attempt, so the row must be droppable after a refit."""
    task = Task().run(SUITE, 1).edit().run(REWRITTEN, 1).edit().run(SUITE, 0)
    found = detect_recoveries(task.events)
    assert [(r.check_key, r.matched_by, r.attempts, r.matcher_version) for r in found] == [
        (SUITE, "classifier", 2, matcher.MATCHER_VERSION)
    ]

    monkeypatch.setattr(matcher, "THRESHOLD", 0.0)  # a false join inflates no exact row
    task = Task().run(SUITE, 1).edit().run("npm run build", 2).edit().run(SUITE, 1).edit()
    task.run(SUITE, 0)
    found = detect_recoveries(task.events)
    assert [(r.matched_by, r.matcher_version) for r in found] == [
        ("classifier", matcher.MATCHER_VERSION)
    ]


def test_the_same_stated_intent_is_its_own_match(monkeypatch: pytest.MonkeyPatch) -> None:
    """Design note section 8 step 4 (MIT-1031): the same Bash description, classifier off."""
    monkeypatch.setattr(matcher, "THRESHOLD", None)
    said = "Run the billing tests"
    task = (
        Task().run(SUITE, 1, description=said).edit().run("npm test billing", 1, description=said)
    )
    task.edit().run("npm test billing", 0, description=said)
    [found] = detect_recoveries(task.events)
    assert (found.check_key, found.matched_by, found.attempts) == (SUITE, "description", 2)
    assert found.matcher_version is None

    other = Task().run(SUITE, 1, description=said).edit()
    other.run("npm test billing", 1, description="Run the refund tests").edit()
    other.run("npm test billing", 0, description="Run the refund tests")
    assert detect_recoveries(other.events) == []


def test_an_episode_is_named_by_its_least_reliable_join(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(matcher, "THRESHOLD", 0.0)  # the classifier would match anything
    said = "Run the billing tests"
    task = Task().run(SUITE, 1, description=said).edit().run(REWRITTEN, 1, description=said)
    task.edit().run(SUITE, 0)  # the original key passes: the description supplied an attempt
    assert [(r.matched_by, r.matcher_version) for r in detect_recoveries(task.events)] == [
        ("description", None)
    ]
    task = Task().run(SUITE, 1, description=said).edit().run(REWRITTEN, 1, description=said)
    task.edit().run("npm test billing", 0, description="Check billing")
    assert [(r.matched_by, r.matcher_version) for r in detect_recoveries(task.events)] == [
        ("classifier", matcher.MATCHER_VERSION)
    ]


def test_turning_the_stated_intent_step_off_falls_through_to_the_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(matcher, "THRESHOLD", 0.0)  # the classifier would match anything
    said = "Run the billing tests"
    task = Task().run(SUITE, 1, description=said).edit().run(REWRITTEN, 1, description=said)
    task.edit().run(REWRITTEN, 0, description=said)
    on, off = CaptureConfig(), CaptureConfig(match_description=False)
    assert [r.matched_by for r in detect_recoveries(task.events, on)] == ["description"]
    assert [r.matched_by for r in detect_recoveries(task.events, off)] == ["classifier"]
