"""Recoveries stored at Stop, locally and over the hosted hook API (MIT-945)."""

import hashlib
import io
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx2
import psycopg
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from commons.cli.main import main
from commons.domain.keys import KeyOptions
from commons.domain.observations import ToolUse
from commons.domain.recoveries import RecoveryCounts
from commons.privacy.keyed import keyed_hash
from commons.service import agent_text, corrections, hook_client, hooks
from commons.service.hook_client import HookBackend, LocalBackend, RemoteBackend
from commons.service.keys import create_key, issue_key
from commons.store import insights
from commons.store.connection import Connection
from commons.store.recoveries import recovery_counts
from commons.store.tasks import start_task
from commons.web.app import build_app

FIXTURE = Path(__file__).parent / "fixtures" / "recovery_replay.json"
HOOK_VERSION = agent_text.hook_version(agent_text.VARIANTS["baseline"])
ROW = "SELECT check_kind::text, matched_by::text, attempts, flaky, subagent, capture_status::text, "
ROW += "excluded, error_signature_hashes, check_key_hash FROM recoveries WHERE task_id = %s "
ROW += "ORDER BY passed_at"


def recoveries(db: psycopg.Connection, task_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in db.execute(ROW, (task_id,)).fetchall()]


def configure(tmp_path: Path, **config: object) -> None:
    path = Path(str(tmp_path / "config.json"))
    current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    path.write_text(json.dumps(current | config), encoding="utf-8")


@pytest.fixture
def local(
    db: psycopg.Connection, reporter: uuid.UUID, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> LocalBackend:
    del reporter  # the backend acts as this machine's reporter
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return LocalBackend(test_connection)


def bash(
    session: str, command: str, exit_code: int, agent: str | None = None, output: str | None = None
) -> ToolUse:
    return ToolUse(session, "Bash", command, None, None, exit_code, agent_id=agent, output=output)


def edit(session: str, text: str, agent: str | None = None) -> ToolUse:
    return ToolUse(session, "Edit", None, "/Users/jdoe/app/billing.py", text, None, agent_id=agent)


def fail_twice_then_pass(backend: HookBackend, session: str, agent: str | None = None) -> None:
    for step in (
        bash(session, "pytest tests/test_billing.py 2>&1 | tail -5", 0, agent, "1 failed in 0.2s"),
        bash(session, "grep -n refund billing.py", 1, agent),
        edit(session, "first try", agent),
        bash(session, "pytest tests/test_billing.py", 1, agent),
        edit(session, "second try", agent),
        bash(session, "pytest tests/test_billing.py", 0, agent),
    ):
        hook_client.on_tool_use(backend, step)


def test_a_replayed_transcript_finds_its_recovery(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    """Events derived from a real Claude Code transcript (scrubbed: keys, ids and paths hashed)."""
    session = str(uuid.uuid4())
    task_id = start_task(db, session, reporter, None)
    for event in json.loads(FIXTURE.read_text(encoding="utf-8")):
        db.execute(
            "INSERT INTO task_events (task_id, kind, data, created_at) VALUES (%s, %s, %s, %s)",
            (task_id, event["kind"], json.dumps(event["data"]), event["at"]),
        )

    hooks.finish_turn(db, session, None, {})

    assert task_id is not None
    [found] = recoveries(db, task_id)
    test = "sha256:f986ccc2fd6a97ada8df7015d71c537245f452f728542929c5e6365cda9d1b56"
    check = hashlib.sha256(f"test_id:{test}".encode()).hexdigest()
    assert found == (
        "test",
        "test_id",
        2,
        False,
        False,
        "pending",
        False,
        ["f42b3df52c8d8727"],
        check,
    )
    passed = db.execute("SELECT passed_at FROM recoveries WHERE task_id = %s", (task_id,))
    assert passed.fetchone() == (datetime.fromisoformat("2026-01-05T10:03:38.058+00:00"),)


def test_stop_stores_a_recovery_once(local: LocalBackend, db: psycopg.Connection) -> None:
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(local, session, None, HOOK_VERSION)
    fail_twice_then_pass(local, session)

    hook_client.on_stop(local, session, None)
    hook_client.on_stop(local, session, None)

    [found] = recoveries(db, task_id)
    assert found[:7] == ("test", "command_key", 2, False, False, "pending", False)
    secret = db.execute(
        "SELECT r.hash_key FROM tasks t JOIN reporters r ON r.id = t.reporter_id WHERE t.id = %s",
        (task_id,),
    ).fetchone()
    assert secret is not None
    # Entry mode keeps the key as its program and a keyed hash (MIT-983).
    key = f"pytest <args:{keyed_hash('pytest tests/test_billing.py', bytes(secret[0]))[:16]}>"
    assert found[8] == hashlib.sha256(f"command_key:{key}".encode()).hexdigest()
    stored = str(db.execute("SELECT * FROM recoveries WHERE task_id = %s", (task_id,)).fetchall())
    assert "billing" not in stored


def test_a_user_prompt_splits_the_attempts(local: LocalBackend, db: psycopg.Connection) -> None:
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(local, session, None, HOOK_VERSION)
    hook_client.on_tool_use(local, bash(session, "pytest", 1))
    hook_client.on_tool_use(local, edit(session, "first try"))
    hook_client.on_prompt(local, session, "try another way")
    hook_client.on_tool_use(local, bash(session, "pytest", 1))
    hook_client.on_tool_use(local, edit(session, "second try"))
    hook_client.on_tool_use(local, bash(session, "pytest", 0))

    hook_client.on_stop(local, session, None)

    assert recoveries(db, task_id) == []
    kinds = db.execute("SELECT kind::text FROM task_events WHERE task_id = %s", (task_id,))
    assert "prompt" in [kind for (kind,) in kinds]


def test_capture_follows_the_config(
    local: LocalBackend, db: psycopg.Connection, tmp_path: Path
) -> None:
    configure(tmp_path, capture={"enabled": False})
    off = str(uuid.uuid4())
    off_task = hook_client.on_session_start(local, off, None, HOOK_VERSION)
    fail_twice_then_pass(local, off)
    hook_client.on_stop(local, off, None)
    configure(tmp_path, capture={"min_failures": 3})
    strict = str(uuid.uuid4())
    strict_task = hook_client.on_session_start(local, strict, None, HOOK_VERSION)
    fail_twice_then_pass(local, strict)
    hook_client.on_stop(local, strict, None)

    assert recoveries(db, off_task) == recoveries(db, strict_task) == []


def test_the_user_prompt_hook_marks_the_prompt_and_reads_no_text(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMMONS_DATABASE_URL", database_url)
    monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    assert main(["init", "--pseudonym", f"prompter-{uuid.uuid4().hex[:8]}"]) == 0
    session = str(uuid.uuid4())
    for event, payload in (
        ("session-start", {"session_id": session, "source": "startup"}),
        ("user-prompt-submit", {"session_id": session, "prompt": "fix the refund bug"}),
    ):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        assert main(["hook", event]) == 0
    with psycopg.connect(database_url) as conn:
        rows = conn.execute(
            "SELECT e.kind::text, e.data FROM task_events e JOIN tasks t ON t.id = e.task_id "
            "WHERE t.session_id = %s",
            (session,),
        ).fetchall()
    assert [kind for kind, _ in rows] == ["prompt"]
    assert sorted(rows[0][1]) == ["at", "prompt_sha256"]
    assert "refund" not in json.dumps(rows)


@pytest.fixture
def app(db: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Starlette:
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))
    configure(tmp_path)

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return build_app(test_connection, hosted=True)


def recording(app: Starlette, key: str) -> tuple[TestClient, list[tuple[str, dict[str, Any]]]]:
    sent: list[tuple[str, dict[str, Any]]] = []

    def record(request: httpx2.Request) -> None:
        sent.append((request.url.path.rsplit("/", 1)[1], json.loads(request.content)))

    recorder = TestClient(app, headers={"authorization": f"Bearer {key}"})
    recorder.event_hooks = {"request": [record]}
    return recorder, sent


def test_a_subagents_recovery_over_http(app: Starlette, db: psycopg.Connection) -> None:
    """Its id goes beside the run and the edit, which older servers check exactly."""
    recorder, sent = recording(app, create_key(db, "sub-remote", admin=False))
    backend = RemoteBackend(recorder)
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    fail_twice_then_pass(backend, session, agent="a1b2c3")
    hook_client.on_tool_use(backend, bash(session, "pytest tests/test_billing.py", 0))
    hook_client.on_prompt(backend, session, "next task")
    hook_client.on_stop(backend, session, None)

    [found] = recoveries(db, task_id)
    assert found[2:5] == (2, False, True)
    tool_uses = [body for step, body in sent if step == "tool-use"]
    assert all(body.get("agent_id") == "a1b2c3" for body in tool_uses[:-1])
    assert "agent_id" not in json.dumps(
        [[b.get("command_run"), b["file_change"]] for b in tool_uses]
    )
    assert [body["capture"] for step, body in sent if step == "stop"] == [
        {
            "enabled": True,
            "min_failures": 2,
            "window_minutes": 60,
            "trigger": "fork",
            "min_attempts": 2,
        }
    ]
    agents = db.execute(
        "SELECT DISTINCT data->>'agent_id' FROM task_events WHERE task_id = %s "
        "AND kind IN ('command_run', 'file_change')",
        (task_id,),
    )
    assert sorted(agents.fetchall(), key=str) == [("a1b2c3",), (None,)]


def test_the_server_checks_what_the_client_sends(app: Starlette, db: psycopg.Connection) -> None:
    key = create_key(db, "shape-remote", admin=False)
    session = str(uuid.uuid4())
    client = TestClient(app, headers={"authorization": f"Bearer {key}"})
    client.post("/api/hooks/session-start", json={"session_id": session})
    bad_agent = {"session_id": session, "agent_id": "a b", "file_change": None}
    bad_capture = {"session_id": session, "used": {}, "capture": {"min_failures": 0}}

    assert client.post("/api/hooks/tool-use", json=bad_agent).status_code == 400
    assert client.post("/api/hooks/stop", json=bad_capture).status_code == 400


def test_a_test_keys_recoveries_are_kept_out_of_the_counts(
    app: Starlette, db: psycopg.Connection
) -> None:
    key = issue_key(db, "recovery-tester", "agent", KeyOptions(test=True)).key
    backend = RemoteBackend(TestClient(app, headers={"authorization": f"Bearer {key}"}))
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    before = recovery_counts(db, 30)
    fail_twice_then_pass(backend, session)
    hook_client.on_stop(backend, session, None)

    assert [row[6] for row in recoveries(db, task_id)] == [True]
    assert recovery_counts(db, 30) == before


def test_excluding_a_task_drops_its_recoveries_and_undo_restores_them(
    local: LocalBackend, db: psycopg.Connection
) -> None:
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(local, session, None, HOOK_VERSION)
    before = recovery_counts(db, 30)
    fail_twice_then_pass(local, session)
    hook_client.on_stop(local, session, None)
    counted = recovery_counts(db, 30)
    assert counted.recoveries == before.recoveries + 1

    assert task_id is not None
    corrections.exclude_task(db, task_id, reason="recovery check", by="owner")

    assert [row[6] for row in recoveries(db, task_id)] == [True]
    assert recovery_counts(db, 30) == before
    one = next(c for c in insights.corrections(db) if c["reason"] == "recovery check")
    corrections.undo(db, one["id"], by="owner")
    assert [row[6] for row in recoveries(db, task_id)] == [False]
    assert recovery_counts(db, 30) == counted


def test_status_and_the_overview_count_recoveries(
    local: LocalBackend, db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    db.execute(
        "UPDATE recoveries SET passed_at = passed_at - interval '1 year', "
        "first_failed_at = first_failed_at - interval '1 year'"
    )
    session = str(uuid.uuid4())
    hook_client.on_session_start(local, session, None, HOOK_VERSION)
    fail_twice_then_pass(local, session)
    build = "npm run build"
    for step in (bash(session, build, 1), edit(session, "x"), bash(session, build, 1)):
        hook_client.on_tool_use(local, step)
    hook_client.on_tool_use(local, bash(session, build, 0))  # no edit since it failed: flaky
    hook_client.on_stop(local, session, None)

    assert recovery_counts(db, 30) == RecoveryCounts(recoveries=1, flaky=1, searched=0)

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    page = " ".join(TestClient(build_app(test_connection)).get("/").text.split())
    assert "1 recoveries, 0% searched Commons first · 1 flaky checks, 50% of checks" in page
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("commons.cli.main.connect", test_connection)
        assert main(["status"]) == 0
    out = capsys.readouterr().out
    assert "recoveries in the last 30 days: 1 (0% searched Commons first), plus 1 flaky" in out


# Bash-only recoveries from the symptoms of real Commons entries (MIT-1033): no file edit, the
# fix is a changed command or a changed environment. Each is (steps, the switch that finds it).
PG17 = "/opt/homebrew/opt/postgresql@17/bin/pg_restore"
BASH_ONLY: dict[str, tuple[list[tuple[str, int]], str]] = {
    "bw-session-prefix": (
        [("bw list items", 1), ("BW_SESSION=abc123 bw list items", 0)],
        "command_variants",
    ),
    "bw-session-export": (
        [
            ("timeout 20 bw list items", 124),
            ("export BW_SESSION=abc123", 0),
            ("timeout 20 bw list items", 0),
        ],
        "env_changes",
    ),
    "gcloud-role": (
        [
            ("gcloud storage ls gs://demo-bucket", 1),
            (
                "gcloud projects add-iam-policy-binding demo --role=roles/viewer",
                0,
            ),
            ("gcloud storage ls gs://demo-bucket", 0),
        ],
        "env_changes",
    ),
    "compose-config": (
        [
            ("docker compose up --wait", 1),
            ("sed -i '' 's/retries: 3/retries: 10/' compose.yaml", 0),
            ("docker compose up --wait", 0),
        ],
        "bash_edits",
    ),
    "pg-restore-version": (
        [("pg_restore -d app dump.custom", 1), (f"{PG17} -d app dump.custom", 0)],
        "command_variants",
    ),
    "eslint-upgrade": (
        [("npx eslint src", 2), ("npm install -D eslint@9.15.0", 0), ("npx eslint src", 0)],
        "env_changes",
    ),
}


def run_bash_only(backend: HookBackend, steps: list[tuple[str, int]]) -> uuid.UUID:
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    for command, code in steps:
        hook_client.on_tool_use(backend, bash(session, command, code))
    hook_client.on_stop(backend, session, None)
    return task_id


# Reruns that look changed but are not, and other checks that only share a program.
NOT_RECOVERIES: dict[str, list[tuple[str, int]]] = {
    "curl-other-urls": [("curl -s https://a.example/x", 1), ("curl -s https://a.example/y", 0)],
    "kubectl-other-resources": [
        ("kubectl get deploy web", 1),
        ("kubectl get pods", 1),
        ("kubectl get svc", 0),
    ],
    "gh-other-prs": [("gh pr view 12", 1), ("gh pr view 13", 1), ("gh pr view 14", 0)],
    "log-redirect": [("npm run build", 1), ("npm run build > build.log 2>&1", 0)],
    "cd-prefix": [("npm run build", 1), ("cd web && npm run build", 0)],
    "grep-for-a-write": [
        ("npm run build", 1),
        ("grep -rn '.write_text(' src", 0),
        ("npm run build", 0),
    ],
    "git-config-read": [("npm run build", 1), ("git config user.email", 0), ("npm run build", 0)],
    "git-branch-switch": [("npm run build", 1), ("git checkout main", 0), ("npm run build", 0)],
}


@pytest.mark.parametrize("name", sorted(NOT_RECOVERIES))
def test_unchanged_reruns_and_other_targets_are_no_recovery(
    name: str,
    local: LocalBackend,
    db: psycopg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))
    configure(tmp_path, capture={"min_failures": 1})
    found = recoveries(db, run_bash_only(local, NOT_RECOVERIES[name]))
    assert [row[3] for row in found] in ([], [True])  # none, or a flaky check


PYTEST_FAILED = "FAILED tests/test_billing.py::test_refund - assert 1 == 2\n1 failed in 0.12s"
CARGO_FAILED = "test parse_money ... FAILED\n\ntest result: FAILED. 0 passed; 1 failed"
# Two failures and a pass, each after an edit; the pass may leave the failing test out.
FAKE_PASSES: dict[str, list[tuple[str, int, str]]] = {
    "pytest-version": [
        ("pytest tests/test_billing.py", 1, PYTEST_FAILED),
        ("pytest --version", 0, "pytest 8.3.0"),
    ],
    "pytest-help": [
        ("pytest tests/test_billing.py", 1, PYTEST_FAILED),
        ("pytest --help", 0, "usage: pytest [options] [file_or_dir]"),
    ],
    "cargo-skip": [
        ("cargo test parse_money", 101, CARGO_FAILED),
        ("cargo test -- --skip parse_money", 0, "test result: ok. 9 passed; 0 failed"),
    ],
    "jest-ignore": [
        ("npx jest src/a.test.js", 1, "FAIL src/a.test.js\nTests: 1 failed, 1 total"),
        ("npx jest --testPathIgnorePatterns src/a.test.js", 0, "Tests: 9 passed, 9 total"),
    ],
}


def run_with_output(backend: HookBackend, steps: list[tuple[str, int, str]]) -> uuid.UUID:
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    (failing, code, output), (passing, passed, summary) = steps
    for attempt in ("first", "second"):
        hook_client.on_tool_use(backend, edit(session, attempt))
        use = ToolUse(session, "Bash", failing, None, None, code, output=output)
        hook_client.on_tool_use(backend, use)
    hook_client.on_tool_use(backend, edit(session, "third"))
    use = ToolUse(session, "Bash", passing, None, None, passed, output=summary)
    hook_client.on_tool_use(backend, use)
    hook_client.on_stop(backend, session, None)
    return task_id


@pytest.mark.parametrize("name", sorted(FAKE_PASSES))
def test_a_pass_that_may_leave_the_failing_test_out_is_no_recovery(
    name: str, local: LocalBackend, db: psycopg.Connection
) -> None:
    found = recoveries(db, run_with_output(local, FAKE_PASSES[name]))
    assert [row[3] for row in found] in ([], [True])  # none, or a flaky check


def test_a_quiet_pass_that_ran_tests_passes_the_failing_ones(
    local: LocalBackend, db: psycopg.Connection
) -> None:
    steps = [
        ("pytest tests/test_billing.py", 1, PYTEST_FAILED),
        ("pytest -q tests", 0, "5 passed in 0.12s"),
    ]
    [found] = recoveries(db, run_with_output(local, steps))
    assert found[2:4] == (2, False)


@pytest.mark.parametrize("name", sorted(BASH_ONLY))
def test_bash_only_recoveries_each_behind_its_switch(
    name: str,
    local: LocalBackend,
    db: psycopg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps, switch = BASH_ONLY[name]
    monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))
    configure(tmp_path, capture={"min_failures": 1})
    [found] = recoveries(db, run_bash_only(local, steps))
    assert (found[2], found[3]) == (1, False)  # one attempt, not flaky

    configure(tmp_path, capture={"min_failures": 1, "matching": {switch: False}})
    assert [row[3] for row in recoveries(db, run_bash_only(local, steps))] in ([], [True])


def test_a_hosted_server_records_the_clients_min_attempts(
    app: Starlette, db: psycopg.Connection, tmp_path: Path
) -> None:
    configure(tmp_path, capture={"min_failures": 1, "min_attempts": 3})
    recorder, _sent = recording(app, create_key(db, "attempts-remote", admin=False))
    task_id = run_bash_only(RemoteBackend(recorder), BASH_ONLY["eslint-upgrade"][0])
    [(recorded,)] = db.execute("SELECT capture_config FROM tasks WHERE id = %s", (task_id,))
    assert (recorded["min_failures"], recorded["min_attempts"]) == (1, 3)


def test_bash_changes_cross_to_a_hosted_server_as_hashes(
    app: Starlette, db: psycopg.Connection, tmp_path: Path
) -> None:
    """Older servers check file_change and command_run exactly: the new fields go beside."""
    configure(tmp_path, capture={"min_failures": 1})
    recorder, sent = recording(app, create_key(db, "bash-remote", admin=False))
    backend = RemoteBackend(recorder)
    tasks = {
        name: run_bash_only(backend, BASH_ONLY[name][0])
        for name in ("compose-config", "eslint-upgrade", "pg-restore-version")
    }
    found = {name: recoveries(db, task_id) for name, task_id in tasks.items()}
    assert [rows[0][2:4] for rows in found.values()] == [(1, False)] * 3
    assert found["pg-restore-version"][0][1] == "command_key"

    uses = [body for step, body in sent if step == "tool-use"]
    assert any(body.get("file_change_tool") == "Bash" for body in uses)
    assert any(body.get("env_change") for body in uses)
    assert all("tool" not in (body["file_change"] or {}) for body in uses)
    assert all({"setup", "target", "scopes"}.isdisjoint(body["command_run"]) for body in uses)
    rows = db.execute(
        "SELECT data FROM task_events WHERE task_id = ANY(%s)", (list(tasks.values()),)
    )
    stored = json.dumps(rows.fetchall())
    for text in ("eslint@9", "retries", "compose.yaml", "postgresql@17"):
        assert text not in stored
