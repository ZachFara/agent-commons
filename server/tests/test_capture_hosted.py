"""Capture by fork with a hosted store (MIT-1021): the fork runs here, the server keeps score."""

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from starlette.types import ASGIApp, Receive, Scope, Send

from commons.domain.recoveries import CaptureConfig
from commons.service import agent_text, capture, hook_client
from commons.service.hook_client import RemoteBackend
from commons.service.keys import create_key
from commons.store.connection import Connection
from commons.web.app import build_app
from test_capture import HOOK_VERSION, RESULT, fork_proposing, recover, recovery_of


@pytest.fixture
def app(db: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Starlette:
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return build_app(test_connection, hosted=True)


def keyed(
    app: ASGIApp, db: psycopg.Connection, name: str
) -> tuple[RemoteBackend, uuid.UUID, dict[str, str]]:
    """A client of the hosted app under a new agent key, the key's reporter and headers."""
    pseudonym = f"{name}-{uuid.uuid4().hex[:8]}"
    key = create_key(db, pseudonym, admin=False)
    row = db.execute("SELECT id FROM reporters WHERE pseudonym = %s", (pseudonym,)).fetchone()
    assert row
    client = TestClient(app, base_url="https://commons.test")
    client.headers["authorization"] = f"Bearer {key}"
    return RemoteBackend(client), row[0], {"authorization": f"Bearer {key}"}


@pytest.fixture
def launched(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    started: list[uuid.UUID] = []
    monkeypatch.setattr(capture, "launch", lambda recovery_id, _cwd: started.append(recovery_id))
    return started


def test_a_hosted_sessions_recovery_is_forked_here_and_scored_there(
    app: Starlette, db: psycopg.Connection, tmp_path: Path, launched: list[uuid.UUID]
) -> None:
    backend, reporter, headers = keyed(app, db, "hosted-forker")
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, "claude-sonnet-4-5", HOOK_VERSION)
    recover(backend, session, failures=3)

    hook_client.on_stop(backend, session, None, str(tmp_path))
    hook_client.on_stop(backend, session, None, str(tmp_path))

    recovery_id, status, *_ = recovery_of(db, task_id)
    assert (launched, status) == ([recovery_id], "forked")
    record = db.execute("SELECT capture_config FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert record
    assert record[0]["trigger_type"] == "fork"

    execute, seen = fork_proposing(db, reporter, propose=True, output=json.dumps(RESULT))
    assert capture.run(backend, recovery_id, str(tmp_path), execute=execute) == "captured"

    [environment] = seen
    assert environment["COMMONS_FORK_SESSION"] == session
    assert environment["COMMONS_FORK_MODEL"] == "claude-sonnet-4-5"
    server = json.loads(environment["COMMONS_FORK_MCP"])["mcpServers"]["commons"]
    assert server["type"] == "http"
    assert server["url"] == "https://commons.test/capture/mcp"
    assert server["headers"] == {"Authorization": headers["authorization"]}
    _, stored, entry_id, cost, version = recovery_of(db, task_id)
    assert (stored, cost["cache_read_input_tokens"]) == ("captured", 18508)
    assert version is not None
    entry = db.execute("SELECT trigger_type::text FROM entries WHERE id = %s", (entry_id,))
    assert entry.fetchone() == ("fork",)


def test_another_key_can_neither_read_nor_score_the_recovery(
    app: Starlette, db: psycopg.Connection, tmp_path: Path, launched: list[uuid.UUID]
) -> None:
    owner, _, owner_key = keyed(app, db, "fork-owner")
    other, _, other_key = keyed(app, db, "fork-other")
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(owner, session, None, HOOK_VERSION)
    recover(owner, session)
    hook_client.on_stop(owner, session, None, str(tmp_path))
    [recovery_id] = launched

    assert other.begin_capture(recovery_id, uuid.uuid4()) is None
    assert other.claim_forks(session, CaptureConfig()) == []
    finish = {
        "recovery_id": str(recovery_id),
        "capture_task_id": str(uuid.uuid4()),
        "cost": {},
        "failed": False,
    }
    client = TestClient(app)
    url = "/api/hooks/capture-finish"
    assert client.post(url, json=finish, headers=other_key).status_code == 400
    bad_cost = finish | {"cost": {"input_tokens": -1}}
    assert client.post(url, json=bad_cost, headers=owner_key).status_code == 400
    assert recovery_of(db, task_id)[1] == "forked"


def test_a_client_that_names_no_trigger_is_recorded_as_not_forking(
    app: Starlette, db: psycopg.Connection
) -> None:
    """Hooks from before MIT-1021 send only detection settings, and never fork."""
    backend, _, headers = keyed(app, db, "old-hooks")
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    body = {"session_id": session, "used": {}, "capture": {"enabled": True}}

    assert TestClient(app).post("/api/hooks/stop", json=body, headers=headers).status_code == 200
    record = db.execute("SELECT capture_config FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert record
    assert record[0]["trigger_type"] == "off"


def server_release(app: Starlette, prompt: str, variant: str) -> ASGIApp:
    """The app as a server on another release: its own capture text and tool names."""

    async def serve(scope: Scope, receive: Receive, send: Send) -> None:
        with pytest.MonkeyPatch.context() as patch:  # the client waits while a request runs
            patch.setattr(agent_text, "CAPTURE_PROMPT", prompt)
            patch.setenv("COMMONS_INSTRUCTIONS_VARIANT", variant)
            await app(scope, receive, send)

    return serve


def test_a_hosted_fork_is_sent_the_text_whose_version_its_rows_record(
    app: Starlette, db: psycopg.Connection, tmp_path: Path, launched: list[uuid.UUID]
) -> None:
    """The server renders the prompt, so client and server releases can differ (MIT-1021)."""
    names = agent_text.WIDER_TRIGGER.replace("n0", "n1")  # find_known_fix, share_fix
    server = server_release(app, "Server release. " + agent_text.CAPTURE_PROMPT, names)
    backend, reporter, _ = keyed(server, db, "old-client")
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    recover(backend, session, failures=3)
    hook_client.on_stop(backend, session, None, str(tmp_path))
    [recovery_id] = launched

    execute, seen = fork_proposing(db, reporter, propose=True, output=json.dumps(RESULT))
    assert capture.run(backend, recovery_id, str(tmp_path), execute=execute) == "captured"

    [environment] = seen
    assert environment["COMMONS_FORK_PROMPT"].startswith("Server release. ")
    allowed = json.loads(environment["COMMONS_FORK_SETTINGS"])["permissions"]["allow"]
    assert "mcp__commons__share_fix" in allowed
    version_id = recovery_of(db, task_id)[4]
    row = db.execute("SELECT hash, surfaces FROM prompt_versions WHERE id = %s", (version_id,))
    version_hash, surfaces = row.fetchone() or (None, None)
    assert surfaces["prompt"].startswith("Server release. ")
    record = db.execute("SELECT capture_config FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert record
    assert record[0]["capture_prompt_version"] == version_hash
