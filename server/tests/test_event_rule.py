"""Attribution model A, the event rule (MIT-959), over synthetic task timelines."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb
from starlette.applications import Starlette
from starlette.testclient import TestClient

import factories
from commons.cli.main import main
from commons.domain.anchors import Anchor
from commons.domain.event_rule import EventVerdict, EventWindow, anchors_touched_at, judge
from commons.domain.observations import ToolUse
from commons.domain.recoveries import TaskEvent
from commons.domain.search import SearchRequest
from commons.domain.usage import Evidence
from commons.service import hook_client
from commons.service import search as search_service
from commons.service.agent_text import VARIANTS, hook_version
from commons.service.hook_client import RemoteBackend
from commons.service.identity import acting_as
from commons.service.keys import create_key
from commons.store import insights
from commons.store.connection import Connection
from commons.store.ranking import outcome_samples
from commons.store.reporters import find_reporter
from commons.web.app import build_app

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
SUITE = "pytest tests/test_billing.py"
HOOK_VERSION = hook_version(VARIANTS["baseline"])
RETRIEVED = T0 + timedelta(minutes=2)


def at(minute: float) -> datetime:
    return T0 + timedelta(minutes=minute)


def run(
    minute: float,
    exit_code: int,
    key: str = SUITE,
    *,
    tests: tuple[tuple[str, ...], tuple[str, ...]] | None = None,
    signature: str | None = None,
) -> list[TaskEvent]:
    """A command run at `minute`, with its test run when it ran tests."""
    stamp = at(minute).isoformat()
    command = {"key": key, "exit_code": exit_code, "is_test": key.startswith("pytest"), "at": stamp}
    events = [TaskEvent("command_run", at(minute), command)]
    if key.startswith("pytest"):
        test: dict[str, object] = {"exit_code": exit_code, "at": stamp}
        if tests is not None:
            test |= {"failed_tests": list(tests[0]), "passed_tests": list(tests[1])}
        if signature:
            test["error_signature"] = {"hash": signature}
        events.insert(0, TaskEvent("test_run", at(minute), test))
    return events


def prompt(minute: float) -> list[TaskEvent]:
    return [TaskEvent("prompt", at(minute))]


def verdict(
    *timeline: list[TaskEvent],
    touched: float | None,
    now: float = 120,
    anchored: bool = True,
    window: EventWindow | None = None,
) -> EventVerdict:
    events = sorted((e for part in timeline for e in part), key=lambda e: e.at)
    touched_at = None if touched is None else at(touched)
    return judge(events, RETRIEVED, touched_at, at(now), anchored=anchored, window=window)


# helpful


def test_anchors_touched_while_failing_then_the_same_check_passes_is_helpful() -> None:
    assert verdict(run(1, 1, signature="s1"), run(4, 0), touched=3) == EventVerdict(
        "helpful", "check_passed", anchors_touched=True, check_passed=True, attempts_after=0
    )


def test_a_same_signature_failure_before_the_pass_counts_as_an_attempt() -> None:
    timeline = (run(1, 1, signature="s1"), run(4, 1, signature="s1"), run(6, 0))
    found = verdict(*timeline, touched=3)
    assert (found.result, found.attempts_after) == ("helpful", 1)


def test_the_same_test_id_passing_in_a_narrower_command_is_the_same_check() -> None:
    failing = run(1, 1, tests=(("test_a",), ("test_b",)))
    narrower = run(4, 0, "pytest tests/test_billing.py::test_a", tests=((), ("test_a",)))
    assert verdict(failing, narrower, touched=3).result == "helpful"


def test_a_rerun_that_lists_no_test_ids_passes_on_its_command_key() -> None:
    """`pytest -q` names the failing test, but a passing `pytest -q` prints only dots."""
    timeline = (run(1, 1, "pytest -q", tests=(("tests/x.py::test_a",), ())), run(4, 0, "pytest -q"))
    assert verdict(*timeline, touched=3).result == "helpful"


def test_a_rerun_naming_none_of_k_still_fails_on_its_command_key() -> None:
    failing = run(1, 1, "pytest -q", tests=(("test_a",), ()), signature="s1")
    other = run(4, 1, "pytest -q", tests=(("test_b",), ()), signature="s2")
    assert verdict(failing, other, touched=3).reason == "new_failure"


# harmful


def test_a_new_signature_on_the_next_run_is_harmful_even_if_it_passes_later() -> None:
    timeline = (run(1, 1, signature="s1"), run(4, 1, signature="s2"), run(6, 0))
    assert verdict(*timeline, touched=3) == EventVerdict(
        "harmful", "new_failure", anchors_touched=True, check_passed=False, attempts_after=1
    )


def test_still_failing_when_the_window_closes_is_harmful() -> None:
    timeline = (run(1, 1, signature="s1"), run(4, 1, signature="s1"), run(50, 0))
    found = verdict(*timeline, touched=3)
    assert (found.result, found.reason, found.check_passed) == ("harmful", "still_failing", False)


# ignored


def test_anchors_never_touched_is_ignored_once_the_window_closes() -> None:
    assert verdict(run(1, 1), touched=None) == EventVerdict(
        "ignored", "anchors_not_touched", anchors_touched=False
    )


def test_a_pass_before_the_anchors_were_touched_is_ignored() -> None:
    assert verdict(run(1, 1), run(3, 0), touched=4, now=5).result == "ignored"


def test_a_touch_after_the_window_is_ignored() -> None:
    assert verdict(run(1, 1), run(40, 0), touched=35).result == "ignored"


# unknown


@pytest.mark.parametrize(
    ("timeline", "touched", "now", "reason"),
    [
        (run(1, 0), 3, 120, "no_failing_check"),  # nothing was failing
        (run(1, 1, "grep -r foo"), 3, 120, "no_failing_check"),  # grep is not a check
        (run(1, 1), 3, 120, "not_rerun"),  # followed, never ran again
        (run(1, 1), 3, 5, "window_open"),  # touched, the check has not run yet
        (run(1, 1), None, 5, "window_open"),  # nothing touched yet
    ],
)
def test_unknown_cases(
    timeline: list[TaskEvent], touched: float | None, now: float, reason: str
) -> None:
    found = verdict(timeline, touched=touched, now=now)
    assert (found.result, found.reason) == ("unknown", reason)


def test_an_entry_without_anchors_is_unknown() -> None:
    assert verdict(run(1, 1), run(4, 0), touched=3, anchored=False).reason == "no_anchors"


def test_the_window_closes_at_the_turn_limit_before_the_minute_limit() -> None:
    """Two turns: the third prompt after the retrieval closes it, before 30 minutes."""
    window = EventWindow(turns=2, minutes=30)
    timeline = (run(1, 1), prompt(3), prompt(4), prompt(5), run(6, 0))
    assert verdict(*timeline, touched=5.5, window=window).result == "ignored"
    assert verdict(*timeline[:-1], run(4.5, 0), touched=3.5, window=window).result == "helpful"


# anchors touched, on the client


def anchor(kind: str, value: str) -> Anchor:
    return {"kind": kind, "value": value}


@pytest.mark.parametrize(
    ("anchor_", "item", "touched"),
    [
        (anchor("file", "src/app/settings.py"), Evidence("x", path="/r/src/app/settings.py"), 1),
        (anchor("file", "settings.py"), Evidence("x", path="/r/src/mysettings.py"), 0),
        (anchor("command", "pip check"), Evidence("pip check --verbose"), 1),
        (anchor("command", "pip check"), Evidence("pip list"), 0),
        (anchor("package", "markupsafe"), Evidence("pip install 'MarkupSafe<2.1'"), 1),
        (anchor("package", "markupsafe"), Evidence("pip show markupsafe"), 0),
        (
            anchor("package", "markupsafe"),
            Evidence("markupsafe<2.1", path="/r/requirements.txt"),
            1,
        ),
        (anchor("package", "markupsafe"), Evidence("markupsafe", path="/r/src/app.py"), 0),
        (anchor("flag", "--no-build-isolation"), Evidence("pip install --no-build-isolation ."), 1),
        (anchor("flag", "--no-build-isolation"), Evidence("--no-build-isolation", path="a.md"), 0),
    ],
)
def test_what_touches_an_anchor(anchor_: Anchor, item: Evidence, touched: int) -> None:
    stamped = Evidence(item.text, at(3), item.path)
    assert anchors_touched_at([anchor_], [stamped]) == (at(3) if touched else None)


def test_the_first_touch_is_returned() -> None:
    anchors = [anchor("file", "setup.cfg"), anchor("command", "pip check")]
    items = [
        Evidence("ls", at(2)),
        Evidence("pip check", at(4)),
        Evidence("[metadata]", at(3), "/r/setup.cfg"),
    ]
    assert anchors_touched_at(anchors, items) == at(3)


# Through the hooks, against the store


FIX = "Pin `markupsafe<2.1` in requirements.txt."


@pytest.fixture
def app(db: psycopg.Connection) -> Starlette:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return build_app(test_connection, hosted=True)


class Hosted:
    """A hosted session whose suite fails, then retrieves an entry anchored on a file."""

    def __init__(self, app: Starlette, db: psycopg.Connection) -> None:
        self.db = db
        name = f"a-{uuid.uuid4().hex[:8]}"
        key = create_key(db, name, admin=False)
        self.client = TestClient(app, headers={"authorization": f"Bearer {key}"})
        self.backend = RemoteBackend(self.client)
        self.session = str(uuid.uuid4())
        self.task_id = hook_client.on_session_start(self.backend, self.session, None, HOOK_VERSION)
        reporter = find_reporter(db, name)
        assert reporter is not None
        word = f"arule{uuid.uuid4().hex[:8]}"
        self.entry_id = factories.entry(db, reporter, symptom=word, fix=FIX)
        db.execute(
            "UPDATE entries SET anchors = %s WHERE id = %s",
            (Jsonb([{"kind": "file", "value": "requirements.txt"}]), self.entry_id),
        )
        self.bash("pytest -q", 1)
        with acting_as(reporter):
            search_service.search(db, SearchRequest(word, self.task_id, None, 5), "claude-x")
        # task events take the clock, a retrieval the transaction's start: put it in order
        db.execute(
            "UPDATE retrievals SET created_at = clock_timestamp() WHERE task_id = %s",
            (self.task_id,),
        )

    def edit(self, path: str, text: str) -> None:
        hook_client.on_tool_use(self.backend, ToolUse(self.session, "Edit", None, path, text, None))

    def bash(self, command: str, exit_code: int) -> None:
        hook_client.on_tool_use(
            self.backend, ToolUse(self.session, "Bash", command, None, None, exit_code)
        )

    def stop(self) -> None:
        hook_client.on_stop(self.backend, self.session, None)

    def verdicts(self) -> dict[str, list[Any]]:
        rows = self.db.execute(
            "SELECT v.attribution_model::text, v.result::text, v.anchors_touched, "
            "v.check_passed, v.attempts_after, v.used_for_credit, v.evidence->>'reason' "
            "FROM attribution_verdicts v JOIN retrievals r ON r.id = v.retrieval_id "
            "WHERE r.task_id = %s",
            (self.task_id,),
        ).fetchall()
        return {model: rest for model, *rest in rows}

    def credited(self) -> tuple[Any, ...] | None:
        return self.db.execute(
            "SELECT v.attribution_model::text, v.result::text FROM credited_verdicts v "
            "JOIN retrievals r ON r.id = v.retrieval_id WHERE r.task_id = %s",
            (self.task_id,),
        ).fetchone()


@pytest.fixture
def hosted(
    app: Starlette, db: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Hosted:
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    return Hosted(app, db)


def test_stop_credits_an_entry_whose_anchor_was_edited_before_the_suite_passed(
    hosted: Hosted,
) -> None:
    hosted.edit("/p/requirements.txt", "markupsafe<2.1\n")
    hosted.bash("pytest -q", 0)
    hosted.stop()
    verdicts = hosted.verdicts()
    assert verdicts["event_rule"] == ["helpful", True, True, 0, True, "check_passed"]
    assert hosted.credited() == ("event_rule", "helpful")


def test_an_entry_the_agent_never_followed_is_ignored(hosted: Hosted) -> None:
    hosted.edit("/p/src/app.py", "x = 1\n")
    hosted.bash("pytest -q", 0)
    hosted.stop()
    assert hosted.verdicts()["event_rule"][:2] == ["ignored", False]
    credited = hosted.credited()
    assert credited is not None
    assert credited[1] == "ignored"


def test_an_undecided_event_rule_leaves_the_diff_check_credited(hosted: Hosted) -> None:
    hosted.stop()  # nothing happened yet: the window is open
    assert hosted.verdicts()["event_rule"][0] == "unknown"
    assert hosted.credited() == ("diff_check", hosted.verdicts()["diff_check"][0])


def test_the_diff_check_vetoes_an_entry_whose_fix_is_not_in_the_work(hosted: Hosted) -> None:
    """A plus B: the anchor was touched, but none of the fix was written."""
    hosted.edit("/p/requirements.txt", "requests==2.31\n")
    hosted.bash("pytest -q", 0)
    hosted.stop()
    verdicts = hosted.verdicts()
    assert (verdicts["event_rule"][0], verdicts["diff_check"][0]) == ("helpful", "ignored")
    assert hosted.credited() == ("diff_check", "ignored")


def test_hooks_that_do_not_look_at_anchors_get_no_event_rule_verdict(hosted: Hosted) -> None:
    retrieval = hosted.db.execute(
        "SELECT id FROM retrievals WHERE task_id = %s", (hosted.task_id,)
    ).fetchone()
    assert retrieval is not None
    body = {"session_id": hosted.session, "used": {str(retrieval[0]): None}}
    assert hosted.client.post("/api/hooks/stop", json=body).status_code == 200
    assert "event_rule" not in hosted.verdicts()


def test_the_store_refuses_anchor_times_without_a_time_zone(hosted: Hosted) -> None:
    body = {"session_id": hosted.session, "used": {}, "anchors_at": {"x": "2026-12-01T09:00"}}
    response = hosted.client.post("/api/hooks/stop", json=body)
    assert response.status_code == 400
    assert "time zone" in response.text


def test_ranking_scores_the_event_rule_where_it_decided(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    """A plus B (MIT-1024): the decided event rule, weighted by how much of the fix B found."""
    entry_id = factories.entry(db, reporter)
    factories.outcome(db, entry_id, reporter)  # B: used, tests passed, so helpful
    assert [s.success for s in outcome_samples(db)[entry_id]] == [True]
    db.execute(
        "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version, "
        "result, used_for_credit) SELECT id, 'event_rule', 'test', 'harmful', true "
        "FROM retrievals WHERE entry_id = %s",
        (entry_id,),
    )
    assert [(s.success, s.use) for s in outcome_samples(db)[entry_id]] == [(False, 1.0)]


def test_commons_report_shows_where_the_event_rule_and_used_disagree(
    hosted: Hosted, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hosted.edit("/p/requirements.txt", "requests==2.31\n")  # the anchor, not the fix
    hosted.bash("pytest -q", 0)
    hosted.stop()

    @contextmanager
    def test_connection() -> Iterator[psycopg.Connection]:
        yield hosted.db

    monkeypatch.setattr("commons.cli.main.connect", test_connection)
    rows = insights.event_rule_agreement(hosted.db)
    assert {"event_rule": "helpful", "used": "no", "retrievals": 1} in [
        {**row, "retrievals": min(row["retrievals"], 1)} for row in rows
    ]
    assert main(["report"]) == 0
    text = capsys.readouterr().out
    assert "event rule against the diff check's used" in text
    [line] = [line for line in text.splitlines() if line.split()[:3] == ["helpful", "used", "no"]]
    assert line.endswith("disagree")


def test_an_index_pointer_before_the_pull_is_judged_from_the_pull(hosted: Hosted) -> None:
    """SessionStart listed the entry before anything failed; the agent pulled it while failing."""
    hosted.db.execute(
        "INSERT INTO retrievals (entry_id, reporter_id, model_id, task_id, rank_position, "
        "score_at_retrieval, relevance, version_factor, outcome_score, excluded, revision, "
        "path, created_at) SELECT entry_id, reporter_id, model_id, task_id, rank_position, "
        "score_at_retrieval, relevance, version_factor, outcome_score, excluded, revision, "
        "'session_index', created_at - interval '1 hour' FROM retrievals WHERE task_id = %s",
        (hosted.task_id,),
    )
    hosted.edit("/p/requirements.txt", "markupsafe<2.1\n")
    hosted.bash("pytest -q", 0)
    hosted.stop()
    assert hosted.verdicts()["event_rule"][:3] == ["helpful", True, True]
