"""The learned matcher for command pairs exact keys miss (MIT-946)."""

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from starlette.testclient import TestClient
from tools import matcher_pairs

from commons.domain import matcher
from commons.domain.matcher import Attempt, description_words, features, probability
from commons.domain.observations import ToolUse
from commons.service import agent_text, hook_client, local_state
from commons.service.hook_client import LocalBackend
from commons.service.keys import create_key
from commons.store.connection import Connection
from commons.web.app import build_app

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
SUITE = "pytest tests/test_billing.py"


def score(first: str, second: str, *, changed: bool = True) -> float:
    earlier = Attempt(first, T0, is_test=first.startswith("pytest"))
    then = Attempt(second, T0 + timedelta(minutes=2), is_test=second.startswith("pytest"))
    return probability(features(earlier, then, code_changed=changed))


def test_known_pairs_score_in_the_order_the_labels_put_them() -> None:
    """Pinned with the committed coefficients; a refit that moves these must be looked at."""
    threshold = matcher.THRESHOLD
    assert threshold is not None
    rerun = score(SUITE, f"{SUITE} -x --lf")
    dashboard = "vitest run src/components/dashboard"
    wider = score(dashboard, f"{dashboard} src/components/charts")
    inspection = score("git log --oneline -1 origin/x", "git log --oneline origin/x -3")
    other_pr = score("land.sh 25", "land.sh 20", changed=False)
    workflow = score("git commit -m <str:1a2b3c4d>", "git push origin HEAD:feat/x")
    unrelated = score(SUITE, "npm run build")
    assert rerun == pytest.approx(0.4506, abs=1e-3)
    assert wider == pytest.approx(0.2919, abs=1e-3)  # a miss: precision comes first
    assert rerun >= threshold > max(wider, inspection, other_pr, workflow, unrelated)
    assert max(other_pr, workflow, unrelated) < 0.05


def test_the_features_read_targets_tests_and_descriptions() -> None:
    words = frozenset(description_words("Run the billing tests", b"k"))
    earlier = Attempt(SUITE, T0, words, "sig", frozenset({"t1"}), is_test=True)
    later = Attempt("pytest -k refund", T0 + timedelta(minutes=90), words, "sig", frozenset({"t1"}))
    named = dict(zip(matcher.FEATURES, features(earlier, later, code_changed=False), strict=True))
    assert named == {
        "both_tests": 0.0,  # the later one isn't marked as a test run
        "same_program": 1.0,
        "same_subcommand": 1.0,
        "key_overlap": pytest.approx(1 / 4),
        "arguments_contained": 0.0,
        "same_target": 1.0,  # by the test id they share
        "same_signature": 1.0,
        "description_overlap": 1.0,
        "code_changed": 0.0,
        "gap": 1.0,  # saturates at the window
    }


def test_description_words_are_keyed_hashes() -> None:
    first = description_words("Run the billing tests again", b"session-a")
    assert first == description_words("run BILLING tests, the again", b"session-a")
    assert set(first).isdisjoint(description_words("Run the billing tests again", b"session-b"))
    assert all(len(word) == 12 and "billing" not in word for word in first)
    assert len(description_words(" ".join(f"w{n}" for n in range(99)), b"k")) == 32


def test_a_session_salt_is_whole_and_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path))
    salt = local_state.session_salt("s1")
    assert len(salt) == 32
    assert local_state.session_salt("s1") == salt
    assert local_state.session_salt("s2") != salt
    assert len(list((tmp_path / "sessions").iterdir())) == 2  # no drafts left behind


@pytest.mark.parametrize("left", [b"", b"short"])
def test_an_empty_or_short_salt_file_is_never_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: bytes
) -> None:
    """A file a crashed or racing hook left part-written is replaced, never used."""
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path))
    local_state.session_salt("s1")
    [path] = (tmp_path / "sessions").iterdir()
    path.write_bytes(left)
    salt = local_state.session_salt("s1")
    assert len(salt) == 32
    assert path.read_bytes() == salt


def test_it_matches_only_at_or_above_the_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    earlier = Attempt(SUITE, T0, is_test=True)
    rewritten = Attempt(f"{SUITE} -x --lf", T0 + timedelta(minutes=2), is_test=True)
    build = Attempt("npm run build", T0 + timedelta(minutes=2))
    assert matcher.same_check(earlier, rewritten, code_changed=True) == pytest.approx(0.4506, 1e-3)
    assert matcher.same_check(earlier, build, code_changed=True) is None
    monkeypatch.setattr(matcher, "THRESHOLD", None)  # off
    assert matcher.same_check(earlier, rewritten, code_changed=True) is None


def test_refitting_the_committed_pairs_gives_the_committed_constants() -> None:
    train, held = matcher_pairs.load()
    coefficients = matcher_pairs.fit(train)
    assert coefficients == matcher.COEFFICIENTS
    chosen = matcher_pairs.choose_threshold(held, coefficients)
    assert (chosen.threshold if chosen else None) == matcher.THRESHOLD
    assert chosen is not None
    assert chosen.precision >= matcher_pairs.MIN_PRECISION
    assert len(train) + len(held) >= 100


def test_the_committed_pairs_hold_no_command_text() -> None:
    rubric = matcher_pairs.rubric_version()
    for line in matcher_pairs.SAVED.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        assert set(row) == {"id", "features", "same", "weight", "held_out", "rubric", "labeler"}
        assert len(row["features"]) == len(matcher.FEATURES)
        assert row["rubric"] == rubric
        assert row["labeler"].startswith("agent")


def transcript(tmp_path: Path, steps: list[dict[str, object]]) -> Path:
    """Write a Claude Code transcript: Bash calls with their results, edits and prompts."""
    lines = []
    for number, step in enumerate(steps):
        at = (T0 + timedelta(minutes=number)).isoformat()
        if "prompt" in step:
            lines.append({"type": "user", "timestamp": at, "message": {"content": step["prompt"]}})
            continue
        tool = "Edit" if "edit" in step else "Bash"
        arguments = {"file_path": "a.py"} if tool == "Edit" else step
        use = {"type": "tool_use", "id": f"t{number}", "name": tool, "input": arguments}
        lines.append({"type": "assistant", "timestamp": at, "message": {"content": [use]}})
        failed = bool(step.get("fails"))
        output = "Exit code 1\nFAILED" if failed else "ok"
        result = {"type": "tool_result", "tool_use_id": f"t{number}", "is_error": failed}
        result["content"] = output
        lines.append({"type": "user", "timestamp": at, "message": {"content": [result]}})
    path = tmp_path / "session.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    return path


def test_candidate_pairs_are_what_the_detector_would_ask_about(tmp_path: Path) -> None:
    path = transcript(
        tmp_path,
        [
            {"command": SUITE, "description": "Run billing tests", "fails": True},
            {"command": "grep -n refund billing.py"},  # not a check
            {"edit": True},
            {"command": f"{SUITE} -x", "description": "Rerun billing tests", "fails": True},
            {"command": SUITE},  # the failing key passes: no pair, its failure closes
            {"command": "npm run build"},  # pairs with the still-open rewritten failure
            {"prompt": "next thing"},
            {"command": "make lint"},  # a new segment: nothing open
        ],
    )
    segments = matcher_pairs.session_runs(path)
    pairs = [
        (earlier.attempt.key, later.attempt.key)
        for segment in segments
        for earlier, later in matcher_pairs.candidate_pairs(segment)
    ]
    assert len(segments) == 2
    assert pairs == [(SUITE, f"{SUITE} -x"), (f"{SUITE} -x", "npm run build")]
    drawn = matcher_pairs.extract([path], 200)
    assert [(row["stratum"], row["weight"]) for row in drawn] == [("similar", 1.0), ("other", 1.0)]
    assert drawn[0]["features"] == [1.0, 1.0, 1.0, 0.6667, 1.0, 1.0, 0.0, 0.5, 1.0, 0.05]


@pytest.fixture
def local(
    db: psycopg.Connection, reporter: uuid.UUID, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> LocalBackend:
    del reporter
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return LocalBackend(test_connection)


def bash(session: str, command: str, exit_code: int, description: str) -> ToolUse:
    return ToolUse(session, "Bash", command, None, None, exit_code, description=description)


def test_stop_stores_a_classifier_match(
    local: LocalBackend, db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    # full_trace: outside it the command keys leave as keyed hashes, without arguments (MIT-983).
    db.execute("UPDATE reporters SET privacy_default = 'full_trace' WHERE id = %s", (reporter,))
    session = str(uuid.uuid4())
    hook_version = agent_text.hook_version(agent_text.VARIANTS["baseline"])
    task_id = hook_client.on_session_start(local, session, None, hook_version)
    edit = ToolUse(session, "Edit", None, "/Users/jdoe/app/billing.py", "fix", None)
    for step in (
        bash(session, SUITE, 1, "Run billing tests"),
        edit,
        bash(session, f"{SUITE} -x --lf", 1, "Rerun failing billing tests"),
        edit,
        bash(session, f"{SUITE} -x --lf", 0, "Rerun failing billing tests"),
    ):
        hook_client.on_tool_use(local, step)
    hook_client.on_stop(local, session, None)

    row = db.execute(
        "SELECT matched_by::text, attempts, matcher_version FROM counted_recoveries "
        "WHERE task_id = %s",
        (task_id,),
    ).fetchall()
    assert row == [("classifier", 2, matcher.MATCHER_VERSION)]
    words = db.execute(
        "SELECT data->'description_words' FROM task_events WHERE task_id = %s "
        "AND kind = 'command_run' ORDER BY created_at",
        (task_id,),
    ).fetchall()
    assert words[1] == words[2]
    assert set(words[0][0]) & set(words[1][0])  # "billing" and "tests", hashed alike
    assert "billing" not in json.dumps(words)


def test_stop_stores_a_description_match(
    local: LocalBackend,
    db: psycopg.Connection,
    reporter: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The agent's stated intent matches on its own (MIT-1031), in the default privacy mode."""
    monkeypatch.setattr(matcher, "THRESHOLD", None)
    del reporter
    session = str(uuid.uuid4())
    hook_version = agent_text.hook_version(agent_text.VARIANTS["baseline"])
    task_id = hook_client.on_session_start(local, session, None, hook_version)
    edit = ToolUse(session, "Edit", None, "/Users/jdoe/app/billing.py", "fix", None)
    for step in (
        bash(session, SUITE, 1, "Run billing tests"),
        edit,
        bash(session, "npm test billing", 1, "Run billing tests"),
        edit,
        bash(session, "npm test billing", 0, "Run billing tests"),
    ):
        hook_client.on_tool_use(local, step)
    hook_client.on_stop(local, session, None)

    row = db.execute(
        "SELECT matched_by::text, attempts, matcher_version FROM counted_recoveries "
        "WHERE task_id = %s",
        (task_id,),
    ).fetchall()
    assert row == [("description", 2, None)]


def test_the_hosted_api_checks_description_words(
    db: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    key = create_key(db, "matcher-remote", admin=False)
    client = TestClient(
        build_app(test_connection, hosted=True), headers={"authorization": f"Bearer {key}"}
    )
    session = str(uuid.uuid4())
    task_id = client.post("/api/hooks/session-start", json={"session_id": session}).json()
    run = {"key": SUITE, "key_version": 1, "exit_code": 1, "is_test": True, "at": T0.isoformat()}

    def send(words: object) -> int:
        body = {"command_run": run, "description_words": words, "file_change": None}
        response = client.post("/api/hooks/tool-use", json={"session_id": session, **body})
        return response.status_code

    assert send(["billing"]) == 400
    assert send(["0" * 12] * 33) == 400
    assert send(["0123456789ab"]) == 200
    stored = db.execute(
        "SELECT data->'description_words' FROM task_events WHERE task_id = %s",
        (task_id["task_id"],),
    ).fetchall()
    assert stored == [(["0123456789ab"],)]
