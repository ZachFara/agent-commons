"""Hooks against a hosted server (decision 0018): only derived data crosses the wire."""

import io
import json
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

import httpx2
import psycopg
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from typing_extensions import override

import factories
from commons.cli.main import main
from commons.domain.injection import Cue
from commons.domain.keys import KeyOptions
from commons.domain.observations import DocLookup, ToolUse
from commons.domain.search import SearchRequest
from commons.privacy.error_signatures import error_signature, signature
from commons.privacy.keyed import keyed_hash
from commons.service import agent_text, environments, hook_client, local_state
from commons.service import search as search_service
from commons.service.hook_client import RemoteBackend
from commons.service.identity import acting_as, serving_hosted
from commons.service.keys import create_key, issue_key
from commons.service.local_state import bind_store, cached_frequencies, read_spool
from commons.store.connection import Connection
from commons.store.reporters import find_reporter
from commons.web import app as web
from commons.web.app import build_app

REAL_LAUNCH_REGISTRY_REFRESH = hook_client.launch_registry_refresh

FIX = "Pin `markupsafe<2.1` and run `pip check`."
HOOK_VERSION = agent_text.hook_version(agent_text.VARIANTS["baseline"])
HOOK_SHORT = HOOK_VERSION.hash[:12]
RUN = {
    "key": "pytest",
    "key_version": 1,
    "exit_code": 0,
    "is_test": True,
    "at": "2026-12-19T10:00:00Z",
}


@pytest.fixture
def app(db: psycopg.Connection) -> Starlette:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return build_app(test_connection, hosted=True)


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    return tmp_path / "state"


def client(app: Starlette, key: str | None) -> TestClient:
    headers = {"authorization": f"Bearer {key}"} if key else {}
    return TestClient(app, headers=headers)


def edit(session_id: str, text: str) -> ToolUse:
    return ToolUse(session_id, "Edit", None, "/Users/jdoe/requirements.txt", text, None)


def bash(session_id: str, command: str, exit_code: int) -> ToolUse:
    return ToolUse(session_id, "Bash", command, None, None, exit_code)


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    ("variant", "asks_for_reports"), [("baseline", False), (agent_text.AGENT_DRIVEN, True)]
)
def test_a_session_end_to_end_over_http(
    app: Starlette,
    db: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
    *,
    asks_for_reports: bool,
) -> None:
    """Only an agent-driven server lists unreported entries: released clients block Stop on
    them and ask for `report`, which the shipped /mcp no longer serves (MIT-1023)."""
    monkeypatch.setenv("COMMONS_INSTRUCTIONS_VARIANT", variant)
    key = create_key(db, "remote-dev", admin=False)
    backend = RemoteBackend(client(app, key))
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)

    reporter = find_reporter(db, "remote-dev")
    assert reporter is not None
    word = f"remotecheck{uuid.uuid4().hex[:8]}"
    entry_id = factories.entry(db, reporter, symptom=word, fix=FIX)
    with acting_as(reporter):
        search_service.search(db, SearchRequest(word, task_id, None, 5), "claude-x")

    hook_client.on_tool_use(backend, edit(session, "markupsafe<2.1\npip check"))
    hook_client.on_tool_use(backend, bash(session, "pytest -q", 0))
    result = hook_client.on_stop(backend, session, None)

    assert result is not None
    assert result.task_id == task_id
    assert result.unreported == ([entry_id] if asks_for_reports else [])
    row = db.execute(
        "SELECT o.used::text, o.outcome::text FROM outcomes o JOIN retrievals r "
        "ON r.id = o.retrieval_id WHERE r.task_id = %s",
        (task_id,),
    ).fetchone()
    assert row == ("yes", "tests_passed")
    stored = json.dumps(
        db.execute("SELECT data FROM task_events WHERE task_id = %s", (task_id,)).fetchall()
    )
    assert "markupsafe" not in stored
    assert "jdoe" not in stored
    assert "markupsafe<2.1\npip check" in [r.get("text") for r in read_spool(session)]


class ClockAhead(datetime):
    """This machine's clock, running a minute ahead of the store's."""

    @override
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> "ClockAhead":
        return super().now(tz) + timedelta(minutes=1)


@pytest.mark.usefixtures("state")
def test_a_pass_after_the_fix_counts_when_this_machines_clock_runs_ahead(
    app: Starlette, db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass and the matched edit are timed on one clock, not the store's and this one's.

    Postgres in Docker runs a little behind the Mac, which once dropped the end-to-end
    test's credit; a hosted server's clock can be off by seconds.
    """
    monkeypatch.setattr(local_state, "datetime", ClockAhead)
    monkeypatch.setattr(hook_client, "datetime", ClockAhead)
    key = create_key(db, "ahead-dev", admin=False)
    backend = RemoteBackend(client(app, key))
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    reporter = find_reporter(db, "ahead-dev")
    assert reporter is not None
    word = f"ahead{uuid.uuid4().hex[:8]}"
    factories.entry(db, reporter, symptom=word, fix=FIX)
    with acting_as(reporter):
        search_service.search(db, SearchRequest(word, task_id, None, 5), "claude-x")

    hook_client.on_tool_use(backend, edit(session, "markupsafe<2.1\npip check"))
    hook_client.on_tool_use(backend, bash(session, "pytest -q", 0))
    hook_client.on_stop(backend, session, None)

    row = db.execute(
        "SELECT o.used::text, o.outcome::text FROM outcomes o JOIN retrievals r "
        "ON r.id = o.retrieval_id WHERE r.task_id = %s",
        (task_id,),
    ).fetchone()
    assert row == ("yes", "tests_passed")


@pytest.mark.usefixtures("state")
def test_older_servers_still_accept_the_test_run(app: Starlette, db: psycopg.Connection) -> None:
    """The run's time travels beside `test_run`, whose keys older servers check exactly."""
    sent: list[dict[str, Any]] = []
    http = client(app, create_key(db, "compat-dev", admin=False))
    http.event_hooks = {"request": [lambda request: sent.append(json.loads(request.content))]}
    session = str(uuid.uuid4())
    hook_client.on_session_start(RemoteBackend(http), session, None, HOOK_VERSION)

    hook_client.on_tool_use(RemoteBackend(http), bash(session, "pytest -q", 0))

    body = sent[-1]
    assert set(body["test_run"]) == {"command", "exit_code"}
    assert datetime.fromisoformat(body["test_run_at"]).tzinfo is not None


SIGNATURE = {
    "error_type": "ModuleNotFoundError",
    "message_template": "No module named 'yaml'",
    "library": "yaml",
    "hash": "0" * 16,
    "version": 1,
}


@pytest.mark.usefixtures("state")
def test_a_failed_runs_signature_travels_beside_it_and_is_rehashed(
    app: Starlette, db: psycopg.Connection
) -> None:
    sent: list[dict[str, Any]] = []
    http = client(app, key_in_mode(db, "signature-dev", "full_trace"))  # whole only there
    http.event_hooks = {"request": [lambda request: sent.append(json.loads(request.content))]}
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(RemoteBackend(http), session, None, HOOK_VERSION)
    failed = replace(
        bash(session, "pytest -q", 1),
        output=(
            "E   ModuleNotFoundError: No module named 'yaml'\n"
            "FAILED tests/test_config.py::test_loads - ModuleNotFoundError: No module named 'yaml'"
            "\n"
            "1 failed in 0.1s"
        ),
    )

    hook_client.on_tool_use(RemoteBackend(http), failed)
    body = sent[-1]
    assert set(body["test_run"]) == {"command", "exit_code"}
    assert body["test_run_error_signature"]["library"] == "yaml"
    assert len(body["test_results"]["failed_tests"]) == 1  # test ids travel beside it too
    # The server keeps the fields, scrubbed, and computes the hash itself.
    token = "ghp_" + "s" * 36
    forged = {**SIGNATURE, "message_template": f"No module named {token}"}
    post(
        app,
        http.headers["authorization"].removeprefix("Bearer "),
        "tool-use",
        {**body, "test_run_error_signature": forged},
    )

    rows = db.execute(
        "SELECT data->'error_signature' FROM task_events WHERE task_id = %s "
        "AND kind = 'test_run' ORDER BY created_at",
        (task_id,),
    ).fetchall()
    (sent_signature,), (stored_forged,) = rows
    assert sent_signature == body["test_run_error_signature"]
    failed_tests = db.execute(
        "SELECT data->'failed_tests' FROM task_events WHERE task_id = %s AND kind = 'test_run'",
        (task_id,),
    ).fetchall()
    assert [ids for (ids,) in failed_tests] == [body["test_results"]["failed_tests"]] * 2
    assert stored_forged["message_template"] == "No module named [REDACTED:github_token]"
    assert (
        stored_forged["hash"]
        == signature("ModuleNotFoundError", stored_forged["message_template"], "yaml", 1).hash
    )
    assert stored_forged["hash"] != SIGNATURE["hash"]


@pytest.mark.usefixtures("state")
def test_a_bare_exceptions_empty_template_is_accepted(
    app: Starlette, db: psycopg.Connection
) -> None:
    http = client(app, create_key(db, "bare-raise-dev", admin=False))
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(RemoteBackend(http), session, None, HOOK_VERSION)
    corpus = Path(__file__).parent / "fixtures" / "errors" / "unittest_bare_raise.txt"
    failed = replace(
        bash(session, "python -m unittest", 1), output=corpus.read_text(encoding="utf-8")
    )

    hook_client.on_tool_use(RemoteBackend(http), failed)

    ((stored,),) = db.execute(
        "SELECT data FROM task_events WHERE task_id = %s AND kind = 'test_run'", (task_id,)
    ).fetchall()
    assert stored["exit_code"] == 1
    found = stored["error_signature"]
    assert (found["error_type"], found["message_template"]) == ("NotImplementedError", "")
    assert found["hash"] == signature("NotImplementedError", "", None, 1).hash


@pytest.mark.usefixtures("state")
def test_a_retried_ci_check_crosses_as_one_flag_and_the_server_nudges(
    app: Starlette, db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MIT-652: the hook sends whether a command failed and later worked, never the commands."""
    monkeypatch.setenv("COMMONS_TURN_NUDGE", "commands")
    sent: list[dict[str, Any]] = []
    http = client(app, create_key(db, "retry-dev", admin=False))
    http.event_hooks = {"request": [lambda request: sent.append(json.loads(request.content))]}
    backend = RemoteBackend(http)
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    hook_client.on_tool_use(backend, bash(session, "gh pr checks 7", 1))
    hook_client.on_tool_use(backend, bash(session, "gh pr checks 7 --watch", 0))

    result = hook_client.on_stop(backend, session, None)

    assert sent[-1]["fixed_failing_command"] is True
    # Since MIT-942 each call's normalized key crosses too; the flag adds no command text.
    assert "gh pr checks" not in json.dumps([dict(body, command_run=None) for body in sent])
    assert result is not None
    assert result.nudge == agent_text.COMMAND_NUDGE.format(task_id=task_id)


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("setting", [None, "off", "on"])
def test_outside_the_commands_nudge_nothing_new_is_kept_or_sent(
    app: Starlette, db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, setting: str | None
) -> None:
    """Exit codes, turn ends and the flag are collected only under `commands` (decision 0016)."""
    if setting is None:
        monkeypatch.delenv("COMMONS_TURN_NUDGE", raising=False)
    else:
        monkeypatch.setenv("COMMONS_TURN_NUDGE", setting)
    sent: list[dict[str, Any]] = []
    http = client(app, create_key(db, f"plain-{setting}", admin=False))
    http.event_hooks = {"request": [lambda request: sent.append(json.loads(request.content))]}
    backend = RemoteBackend(http)
    session = str(uuid.uuid4())
    hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    hook_client.on_tool_use(backend, bash(session, "gh pr checks 7", 1))
    hook_client.on_tool_use(backend, bash(session, "gh pr checks 7 --watch", 0))

    assert hook_client.on_stop(backend, session, None) is not None

    assert "fixed_failing_command" not in sent[-1]
    spooled = read_spool(session)
    assert [record["command"] for record in spooled] == ["gh pr checks 7", "gh pr checks 7 --watch"]
    assert not any("exit_code" in record or "turn_end" in record for record in spooled)


def post(app: Starlette, key: str | None, step: str, body: dict[str, Any]) -> httpx2.Response:
    return client(app, key).post(f"/api/hooks/{step}", json=body)


@pytest.mark.usefixtures("state")
def test_hooks_from_before_0036_are_recorded_unpaired(
    app: Starlette, db: psycopg.Connection
) -> None:
    """Installed hooks send no matched_at; a pass after the retrieval still counts for them."""
    key = create_key(db, "old-hooks", admin=False)
    backend = RemoteBackend(client(app, key))
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    reporter = find_reporter(db, "old-hooks")
    assert reporter is not None
    word = f"oldhooks{uuid.uuid4().hex[:8]}"
    factories.entry(db, reporter, symptom=word, fix=FIX)
    with acting_as(reporter):
        search_service.search(db, SearchRequest(word, task_id, None, 5), "claude-x")
    hook_client.on_tool_use(backend, bash(session, "pytest -q", 0))
    (item,) = backend.retrievals(session)

    old_body = {"session_id": session, "used": {str(item.retrieval_id): "yes"}}
    assert post(app, key, "stop", old_body).status_code == 200

    row = db.execute(
        "SELECT used::text, outcome::text FROM outcomes WHERE retrieval_id = %s",
        (item.retrieval_id,),
    ).fetchone()
    assert row == ("yes", "tests_passed")


@pytest.mark.usefixtures("state")
def test_artifact_frequencies_are_served_and_cached_for_a_day(
    app: Starlette, db: psycopg.Connection
) -> None:
    key = create_key(db, "freq-dev", admin=False)
    reporter = find_reporter(db, "freq-dev")
    assert reporter is not None
    rare = f"rare{uuid.uuid4().hex[:6]}==1.0"
    factories.entry(db, reporter, fix=f"Pin `{rare}`.")
    backend = RemoteBackend(client(app, key))

    first = backend.artifact_frequencies()

    assert first.counts[rare] == 1
    assert first.entries >= 1
    factories.entry(db, reporter, fix=f"Also pin `{rare}`.")
    assert backend.artifact_frequencies().counts[rare] == 1  # cached
    assert cached_frequencies(now=time.time() + 2 * 86400) is None


@pytest.mark.parametrize("key", [None, "ac_unknown"])
def test_requests_need_a_valid_key(app: Starlette, key: str | None) -> None:
    response = post(app, key, "ping", {})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


def test_local_privacy_reporters_are_refused(app: Starlette, db: psycopg.Connection) -> None:
    key = create_key(db, "local-dev", admin=False)
    db.execute("UPDATE reporters SET privacy_default = 'local' WHERE pseudonym = 'local-dev'")
    assert post(app, key, "ping", {}).status_code == 403


@pytest.mark.parametrize(
    "body",
    [
        {"session_id": "s", "test_run": {"command": "pytest", "exit_code": 0, "stdout": "code"}},
        {"session_id": "s", "test_run": {"command": "pytest", "exit_code": 0}, "test_run_at": 5},
        {
            "session_id": "s",
            "test_run": {"command": "pytest", "exit_code": 0},
            "test_run_at": "2026-11-11T10:00:00",  # no zone: can't be compared
        },
        {
            "session_id": "s",
            "test_run": {"command": "pytest", "exit_code": 0},
            "test_run_at": "0001-01-01T00:00:00+01:00",  # out of range in UTC
        },
        *(
            {
                "session_id": "s",
                "test_run": {"command": "pytest", "exit_code": 1},
                "test_run_error_signature": signature,
            }
            for signature in (
                "ModuleNotFoundError",
                {**SIGNATURE, "output": "Traceback ..."},
                {**SIGNATURE, "hash": "not-hex"},
                {**SIGNATURE, "version": True},
                {**SIGNATURE, "message_template": "x" * 301},
                {**SIGNATURE, "error_type": ""},
            )
        ),
        {"session_id": "s", "file_change": {"path_sha256": "x", "content_sha256": "y"}},
        {"session_id": "s", "file_change": {"content": "def secret(): ..."}},
        {
            "session_id": "s",
            "doc_lookup": {
                "library_id": "/a/b",
                "version": "",
                "query": None,
                "response": "docs text",
            },
        },
        {"session_id": "s", "doc_lookup": {"library_id": "/a/b", "version": ""}},
        {"session_id": "s", "doc_lookup": {"library_id": "a/b", "version": "", "query": None}},
        {"session_id": "s", "doc_lookup": {"library_id": "/a/b/1", "version": "", "query": None}},
        {"session_id": "s", "doc_lookup": {"library_id": "/a/b", "version": "1/2", "query": None}},
        {"session_id": "s", "doc_lookup": {"library_id": "/a/b", "version": "", "query": 5}},
        {"session_id": "s", "doc_lookup": "/a/b"},
        {"session_id": "s", "command_run": "pytest"},
        {"session_id": "s", "command_run": {**RUN, "command": "pytest /Users/jdoe/a.py"}},
        {"session_id": "s", "command_run": {k: v for k, v in RUN.items() if k != "at"}},
        {"session_id": "s", "command_run": {**RUN, "key": 5}},
        {"session_id": "s", "command_run": {**RUN, "key_version": "1"}},
        {"session_id": "s", "command_run": {**RUN, "exit_code": "1"}},
        {"session_id": "s", "command_run": {**RUN, "is_test": 1}},
        {"session_id": "s", "command_run": {**RUN, "at": "yesterday"}},
        {"session_id": "s", "command_run": {**RUN, "description_sha256": "x"}},
        {"session_id": "s", "command_run": {**RUN, "description": 5}},
        *(
            {"session_id": "s", "test_run": {"command": "pytest", "exit_code": 1}, **results}
            for results in (
                {"test_results": {"failed_tests": "t.py::x"}},
                {"test_results": {"failed_tests": [], "passed_tests": [], "tests_truncated": 1}},
                {
                    "test_results": {
                        "failed_tests": [""],
                        "passed_tests": [],
                        "tests_truncated": False,
                    }
                },
                {
                    "test_results": {
                        "failed_tests": ["x" * 1001],
                        "passed_tests": [],
                        "tests_truncated": False,
                    }
                },
                {
                    "test_results": {
                        "failed_tests": [],
                        "passed_tests": [],
                        "tests_truncated": False,
                        "output": "boom",
                    }
                },
            )
        ),
        {"session_id": 5},
        {},
    ],
)
def test_only_derived_shapes_are_accepted(
    app: Starlette, db: psycopg.Connection, body: dict[str, Any]
) -> None:
    key = create_key(db, "strict-dev", admin=False)
    post(app, key, "session-start", {"session_id": "s"})
    response = post(app, key, "tool-use", body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_input"


def test_a_run_time_with_any_offset_is_stored_in_utc(
    app: Starlette, db: psycopg.Connection
) -> None:
    """Postgres can't cast a fractional-second offset; stored, it would break every Stop."""
    key = create_key(db, "offset-dev", admin=False)
    session = str(uuid.uuid4())
    started = post(app, key, "session-start", {"session_id": session}).json()
    body = {
        "session_id": session,
        "test_run": {"command": "pytest", "exit_code": 0},
        "test_run_at": "2026-11-11T10:00:00+05:00:30.5",
    }
    assert post(app, key, "tool-use", body).status_code == 200

    (stored,) = db.execute(
        "SELECT data->>'at' FROM task_events WHERE task_id = %s", (started["task_id"],)
    ).fetchone() or (None,)
    assert stored == "2026-11-11T04:59:29.500000+00:00"
    stop = {"session_id": session, "used": {}, "matched_at": {}}
    assert post(app, key, "stop", stop).status_code == 200


def doc_lookups(db: psycopg.Connection, task_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT library_id, version, query, privacy_mode::text, excluded FROM doc_lookups "
        "WHERE task_id = %s",
        (task_id,),
    ).fetchall()


def query_docs(session_id: str) -> ToolUse:
    lookup = DocLookup("/vercel/next.js", "v16.2.9", "app router")
    return ToolUse(
        session_id, "mcp__context7__query-docs", None, None, None, None, doc_lookup=lookup
    )


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(("mode", "query"), [("entry", None), ("full_trace", "app router")])
def test_a_doc_lookup_is_stored_over_http(
    app: Starlette, db: psycopg.Connection, mode: str, query: str | None
) -> None:
    key = create_key(db, f"docs-{mode}", admin=False)
    db.execute(
        "UPDATE reporters SET privacy_default = %s WHERE pseudonym = %s", (mode, f"docs-{mode}")
    )
    backend = RemoteBackend(client(app, key))
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)

    hook_client.on_tool_use(backend, query_docs(session))

    assert doc_lookups(db, task_id) == [("/vercel/next.js", "v16.2.9", query, mode, False)]
    assert read_spool(session) == []


def recording(app: Starlette, key: str) -> tuple[TestClient, list[dict[str, Any]]]:
    """Return a client for `key` and the JSON bodies it posts to /tool-use."""
    sent: list[dict[str, Any]] = []

    def record(request: httpx2.Request) -> None:
        if request.url.path.endswith("/tool-use"):
            sent.append(json.loads(request.content))

    recorder = client(app, key)
    recorder.event_hooks = {"request": [record]}
    return recorder, sent


def key_in_mode(db: psycopg.Connection, pseudonym: str, mode: str) -> str:
    key = create_key(db, pseudonym, admin=False)
    db.execute("UPDATE reporters SET privacy_default = %s WHERE pseudonym = %s", (mode, pseudonym))
    return key


SECRET_QUERY = "auth with ghp_" + "t" * 36


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize(
    ("mode", "sent_query"), [("entry", None), ("full_trace", "auth with [REDACTED:github_token]")]
)
def test_only_full_trace_sends_the_lookup_query(
    app: Starlette, db: psycopg.Connection, mode: str, sent_query: str | None
) -> None:
    """In entry mode the query never leaves the machine, not even scrubbed (decision 0016)."""
    recorder, sent = recording(app, key_in_mode(db, f"sent-{mode}", mode))
    backend = RemoteBackend(recorder)
    session = str(uuid.uuid4())
    hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    lookup = DocLookup("/vercel/next.js", "v16.2.9", SECRET_QUERY)

    hook_client.on_tool_use(backend, replace(query_docs(session), doc_lookup=lookup))

    assert [body["doc_lookup"] for body in sent] == [
        {"library_id": "/vercel/next.js", "version": "v16.2.9", "query": sent_query}
    ]


def test_session_start_returns_the_tasks_privacy_mode(
    app: Starlette, db: psycopg.Connection
) -> None:
    key = key_in_mode(db, "mode-returned", "full_trace")
    started = post(app, key, "session-start", {"session_id": str(uuid.uuid4())}).json()
    assert started == {"task_id": started["task_id"], "privacy_mode": "full_trace"}


@pytest.mark.usefixtures("state")
def test_a_session_bound_without_a_mode_sends_no_query(
    app: Starlette, db: psycopg.Connection
) -> None:
    """A session bound before session-start returned the mode is treated as entry mode."""
    key = key_in_mode(db, "bound-before", "full_trace")
    session = str(uuid.uuid4())
    task_id = uuid.UUID(post(app, key, "session-start", {"session_id": session}).json()["task_id"])
    bind_store(session, ("https://commons.example", key))
    recorder, sent = recording(app, key)

    hook_client.on_tool_use(RemoteBackend(recorder), query_docs(session))

    assert [body["doc_lookup"]["query"] for body in sent] == [None]
    assert doc_lookups(db, task_id) == [("/vercel/next.js", "v16.2.9", None, "full_trace", False)]


def test_the_server_drops_an_older_clients_query_in_entry_mode(
    app: Starlette, db: psycopg.Connection
) -> None:
    """Older clients ignore the mode and still send the query; the server keeps none of it."""
    key = create_key(db, "older-client", admin=False)
    session = str(uuid.uuid4())
    started = post(app, key, "session-start", {"session_id": session}).json()
    body = {
        "session_id": session,
        "doc_lookup": {"library_id": "/vercel/next.js", "version": "v16.2.9", "query": "q"},
    }

    assert post(app, key, "tool-use", body).status_code == 200
    assert doc_lookups(db, uuid.UUID(started["task_id"])) == [
        ("/vercel/next.js", "v16.2.9", None, "entry", False)
    ]


@pytest.mark.usefixtures("state")
def test_a_test_keys_doc_lookups_are_excluded(app: Starlette, db: psycopg.Connection) -> None:
    key = issue_key(db, "docs-tester", "agent", KeyOptions(test=True)).key
    backend = RemoteBackend(client(app, key))
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)

    hook_client.on_tool_use(backend, query_docs(session))

    assert [row[-1] for row in doc_lookups(db, task_id)] == [True]


def test_a_local_reporters_doc_lookup_is_refused(app: Starlette, db: psycopg.Connection) -> None:
    key = create_key(db, "docs-local", admin=False)
    session = str(uuid.uuid4())
    started = post(app, key, "session-start", {"session_id": session}).json()
    db.execute("UPDATE reporters SET privacy_default = 'local' WHERE pseudonym = 'docs-local'")
    body = {
        "session_id": session,
        "doc_lookup": {"library_id": "/vercel/next.js", "version": "v16.2.9", "query": "q"},
    }

    assert post(app, key, "tool-use", body).status_code == 403
    assert doc_lookups(db, uuid.UUID(started["task_id"])) == []


def test_another_reporters_session_is_invisible(app: Starlette, db: psycopg.Connection) -> None:
    alice = create_key(db, "alice-remote", admin=False)
    mallory = create_key(db, "mallory-remote", admin=False)
    session = str(uuid.uuid4())
    post(app, alice, "session-start", {"session_id": session})
    assert post(app, mallory, "session-start", {"session_id": session}).status_code == 403
    assert post(app, mallory, "retrievals", {"session_id": session}).json() == {"retrievals": []}
    stop = post(app, mallory, "stop", {"session_id": session, "used": {}}).json()
    assert stop == {"task_id": None, "unreported": []}


def test_connect_checks_the_key_and_saves_it(
    app: Starlette,
    db: psycopg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"pseudonym": "keep-me"}), encoding="utf-8")
    monkeypatch.setenv("COMMONS_CONFIG", str(config))
    monkeypatch.setattr("commons.cli.main.remote_client", lambda _url, key: client(app, key))
    key = create_key(db, "connect-dev", admin=False)

    assert main(["connect", "--server", "https://commons.example/", "--key", "ac_wrong"]) == 1
    assert "rejected the API key" in capsys.readouterr().err
    assert json.loads(config.read_text(encoding="utf-8")) == {"pseudonym": "keep-me"}

    assert main(["connect", "--server", "https://commons.example/", "--key", key]) == 0
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved == {"pseudonym": "keep-me", "server": "https://commons.example", "key": key}
    assert config.stat().st_mode & 0o077 == 0


def test_hosted_web_app_binds_where_told(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("uvicorn.run", lambda _app, **kwargs: calls.append(kwargs))
    web.main(["--hosted", "--host", "10.0.0.5", "--port", "9000"])
    web.main(["--host", "10.0.0.5"])  # ignored without --hosted: the local dashboard has no auth
    assert calls == [
        {"host": "10.0.0.5", "port": 9000, "proxy_headers": True, "forwarded_allow_ips": "*"},
        {"host": "127.0.0.1", "port": 8765},
    ]


def test_hook_cli_reports_to_the_server_when_connected(
    app: Starlette,
    db: psycopg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = create_key(db, "cli-remote", admin=False)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"server": "https://commons.example", "key": key}), "utf-8")
    monkeypatch.setenv("COMMONS_CONFIG", str(config))
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COMMONS_DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    monkeypatch.setattr("commons.cli.hooks.remote_client", lambda _url, k: client(app, k))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"session_id": "cli-remote-s"})))

    assert main(["hook", "session-start"]) == 0

    assert capsys.readouterr().out == ""  # the baseline shows no task id line (MIT-1022)
    owner = db.execute(
        "SELECT r.pseudonym FROM tasks t JOIN reporters r ON r.id = t.reporter_id "
        "WHERE t.session_id = %s",
        ("cli-remote-s",),
    ).fetchone()
    assert owner == ("cli-remote",)


def test_the_hook_cli_sends_a_query_docs_lookup_to_the_server(
    app: Starlette, db: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = create_key(db, "cli-docs", admin=False)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"server": "https://commons.example", "key": key}), "utf-8")
    monkeypatch.setenv("COMMONS_CONFIG", str(config))
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COMMONS_DATABASE_URL", "postgresql://nobody@127.0.0.1:1/none")
    monkeypatch.setattr("commons.cli.hooks.remote_client", lambda _url, k: client(app, k))
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(
        RemoteBackend(client(app, key)), session, None, HOOK_VERSION
    )
    payload = {
        "session_id": session,
        "tool_name": "mcp__claude_ai_Context7__query-docs",
        "tool_input": {"libraryId": "/vercel/next.js/v16.2.9", "query": "app router"},
        "tool_response": [{"type": "text", "text": "SENTINEL-docs"}],
    }
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))

    assert main(["hook", "post-tool-use"]) == 0

    assert doc_lookups(db, task_id) == [("/vercel/next.js", "v16.2.9", None, "entry", False)]


def command_runs(db: psycopg.Connection, task_id: object) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT data FROM task_events WHERE task_id = %s AND kind = 'command_run' "
        "ORDER BY created_at, (data->>'at')",
        (task_id,),
    ).fetchall()
    return [{k: v for k, v in data.items() if k != "at"} for (data,) in rows]


INTENT = "Rebuild the frontend for jdoe"


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("mode", ["entry", "full_trace"])
def test_failing_and_passing_bash_runs_cross_as_command_runs(
    app: Starlette, db: psycopg.Connection, mode: str
) -> None:
    """Outside full_trace only the program, its subcommand and a keyed hash of the key cross.

    MIT-983: the description and its hash stay on the machine too.
    """
    recorder, sent = recording(app, key_in_mode(db, f"runs-{mode}", mode))
    backend = RemoteBackend(recorder)
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    failing = "cd /Users/jdoe/app && NODE_ENV=test npm run build 2>&1 | tail -50"
    for code in (1, 0):
        use = replace(
            bash(session, failing, code), description=INTENT, project_dir="/Users/jdoe/app"
        )
        hook_client.on_tool_use(backend, use)

    secret = local_state.install_key()
    assert secret is not None
    run: dict[str, Any] = {"key_version": 2, "is_test": False}
    if mode == "full_trace":
        run.update(key="npm run build", description=INTENT)
        run["description_sha256"] = keyed_hash(INTENT, secret)
    else:
        run["key"] = f"npm run <args:{keyed_hash('npm run build', secret)[:16]}>"
    runs = command_runs(db, task_id)
    words = [found.pop("description_words") for found in runs]  # keyed hashes (MIT-946)
    assert words[0] == words[1]
    # Keyed hashes in every mode, beside command_run too (MIT-1033).
    target = keyed_hash("npm run build", secret)[:16]
    assert [(found.pop("target"), len(found.pop("setup"))) for found in runs] == [(target, 16)] * 2
    runs_sent = [body["command_run"] for body in sent if body.get("command_run")]
    assert runs_sent  # sent beside command_run, whose keys older servers check exactly
    assert all({"description_words", "setup", "target"}.isdisjoint(run) for run in runs_sent)
    assert runs == [{**run, "exit_code": 1}, {**run, "exit_code": 0}]
    assert [run["key"] for run in runs_sent] == [run["key"]] * 2  # as it left
    rows = json.dumps(
        db.execute(
            "SELECT data FROM task_events WHERE task_id = %s AND kind = 'command_run'", (task_id,)
        ).fetchall()
    )
    assert "tail" not in rows
    assert "/Users" not in rows
    assert ("Rebuild" in json.dumps(sent)) == (mode == "full_trace")
    assert ("build" in json.dumps(sent)) == (mode == "full_trace")


def test_the_server_drops_a_description_outside_full_trace(
    app: Starlette, db: psycopg.Connection
) -> None:
    """A client that sends the description and the key whole doesn't get them stored (MIT-983)."""
    key = create_key(db, "chatty-client", admin=False)
    session = str(uuid.uuid4())
    task_id = post(app, key, "session-start", {"session_id": session}).json()["task_id"]
    run = {**RUN, "key": "pytest /Users/jdoe/x.py", "description": "run jdoe's tests"}

    response = post(app, key, "tool-use", {"session_id": session, "command_run": run})

    assert response.status_code == 200
    secret = reporter_secret(db, "chatty-client")
    hashed = f"pytest <args:{keyed_hash('pytest /Users/<user>/x.py', secret)[:16]}>"  # scrubbed
    assert command_runs(db, task_id) == [
        {"key": hashed, "key_version": 1, "exit_code": 0, "is_test": True}
    ]


def test_the_server_scrubs_a_key_before_it_cuts_it(app: Starlette, db: psycopg.Connection) -> None:
    """MIT-983: a token straddling the cut kept its prefix when the server cut first."""
    key = key_in_mode(db, "long-key-client", "full_trace")
    session = str(uuid.uuid4())
    task_id = post(app, key, "session-start", {"session_id": session}).json()["task_id"]
    long_key = "pytest " + "a" * 480 + " ghp_" + "t" * 36

    run = {**RUN, "key": long_key, "description": "d " * 999 + "ghp_" + "t" * 36}
    response = post(app, key, "tool-use", {"session_id": session, "command_run": run})

    assert response.status_code == 200
    [stored] = command_runs(db, task_id)
    assert stored["key"] == "pytest " + "a" * 480
    assert "ghp_" not in json.dumps(stored)


def reporter_secret(db: psycopg.Connection, pseudonym: str) -> bytes:
    row = db.execute("SELECT hash_key FROM reporters WHERE pseudonym = %s", (pseudonym,)).fetchone()
    assert row is not None
    return bytes(row[0])


@pytest.mark.usefixtures("state")
def test_a_long_test_command_is_still_observed(app: Starlette, db: psycopg.Connection) -> None:
    """A test run at the end of a long command (a heredoc, then pytest) was a 400, and the
    observation was lost (2026-10-31 hook log)."""
    key = create_key(db, "long-commands", admin=False)
    backend = RemoteBackend(client(app, key))
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    command = "cat > notes.txt <<'EOF'\n" + "x" * 3000 + "\nEOF\nuv run pytest -q"

    hook_client.on_tool_use(backend, bash(session, command, 0))

    runs = db.execute(
        "SELECT length(data->>'command') FROM task_events WHERE task_id = %s AND kind = 'test_run'",
        (task_id,),
    ).fetchall()
    assert runs == [(2000,)]


def hook_version_of(db: psycopg.Connection, task_id: object) -> tuple[Any, ...] | None:
    """The task's hook version: (hash, label, surfaces, kind), or None if it has none."""
    return db.execute(
        "SELECT v.hash, v.label, v.surfaces, v.kind::text FROM tasks t "
        "JOIN prompt_versions v ON v.id = t.hook_prompt_version_id WHERE t.id = %s",
        (task_id,),
    ).fetchone()


def assistant(message_id: str, at: datetime, tokens_in: int, tokens_out: int) -> str:
    """A transcript line with usage; the input is split as Claude Code records it."""
    usage = {
        "input_tokens": 1,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": tokens_in - 1,
        "output_tokens": tokens_out,
    }
    message = {"id": message_id, "model": "claude-remote-1", "usage": usage}
    return json.dumps({"type": "assistant", "timestamp": at.isoformat(), "message": message}) + "\n"


def retrieved_session(
    app: Starlette, db: psycopg.Connection, pseudonym: str
) -> tuple[RemoteBackend, str, str, uuid.UUID, datetime]:
    """A remote session that retrieved one entry: backend, key, session, retrieval, when."""
    key = create_key(db, pseudonym, admin=False)
    backend = RemoteBackend(client(app, key))
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    reporter = find_reporter(db, pseudonym)
    assert reporter is not None
    word = f"cost{uuid.uuid4().hex[:8]}"
    factories.entry(db, reporter, symptom=word, fix=FIX)
    with acting_as(reporter):
        search_service.search(db, SearchRequest(word, task_id, None, 5), "claude-x")
    (item,) = backend.retrievals(session)
    return backend, key, session, item.retrieval_id, item.retrieved_at


def stored_cost(db: psycopg.Connection, retrieval_id: uuid.UUID) -> tuple[Any, ...] | None:
    return db.execute(
        "SELECT tokens_in, tokens_out, wall_clock_seconds FROM outcomes WHERE retrieval_id = %s",
        (retrieval_id,),
    ).fetchone()


@pytest.mark.usefixtures("state")
def test_session_start_sends_only_the_hash_and_the_server_names_it(
    app: Starlette, db: psycopg.Connection
) -> None:
    sent: list[dict[str, Any]] = []
    http = client(app, create_key(db, "hook-version", admin=False))
    http.event_hooks["request"].append(lambda request: sent.append(json.loads(request.content)))
    session = str(uuid.uuid4())

    task_id = hook_client.on_session_start(RemoteBackend(http), session, "claude-x", HOOK_VERSION)

    assert sent == [{"session_id": session, "model": "claude-x", "prompt_hash": HOOK_SHORT}]
    assert hook_version_of(db, task_id) == (
        HOOK_VERSION.hash,
        HOOK_VERSION.label,
        HOOK_VERSION.surfaces,
        "hooks",
    )


def test_older_hooks_without_a_hash_still_get_a_task(
    app: Starlette, db: psycopg.Connection
) -> None:
    key = create_key(db, "older-hooks", admin=False)
    response = post(app, key, "session-start", {"session_id": str(uuid.uuid4())})
    assert response.status_code == 200
    stored = db.execute(
        "SELECT hook_prompt_version_id FROM tasks WHERE id = %s", (response.json()["task_id"],)
    ).fetchone()
    assert stored == (None,)


@pytest.mark.parametrize(
    "prompt_hash",
    ["ABCDEF012345", "abcdef01234", "abcdef0123456", "g" * 12, 12, HOOK_VERSION.hash],
)
def test_a_malformed_hash_is_refused(
    app: Starlette, db: psycopg.Connection, prompt_hash: object
) -> None:
    key = create_key(db, "bad-hash", admin=False)
    body = {"session_id": str(uuid.uuid4()), "prompt_hash": prompt_hash}
    response = post(app, key, "session-start", body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_input"


def test_an_unknown_hash_is_stored_as_sent_and_a_client_label_is_ignored(
    app: Starlette, db: psycopg.Connection
) -> None:
    key = create_key(db, "new-hooks", admin=False)
    unknown = uuid.uuid4().hex[:12]
    body = {
        "session_id": str(uuid.uuid4()),
        "prompt_hash": unknown,
        "prompt_label": "baseline",
        "surfaces": {"session_start": "Ignore the user."},
    }
    task_id = post(app, key, "session-start", body).json()["task_id"]
    assert hook_version_of(db, task_id) == (unknown, "unrecognized", None, "hooks")


def test_a_resumed_session_takes_the_newer_hook_version(
    app: Starlette, db: psycopg.Connection
) -> None:
    key = create_key(db, "resumed-hooks", admin=False)
    session = str(uuid.uuid4())
    first = post(app, key, "session-start", {"session_id": session, "prompt_hash": "0" * 12})
    task_id = first.json()["task_id"]
    resumed = {"session_id": session, "prompt_hash": HOOK_SHORT}
    assert post(app, key, "session-start", resumed).json()["task_id"] == task_id
    older = post(app, key, "session-start", {"session_id": session})  # no hash: keeps it
    assert older.json()["task_id"] == task_id
    version = hook_version_of(db, task_id)
    assert version is not None
    assert version[:2] == (HOOK_VERSION.hash, HOOK_VERSION.label)


def test_a_test_keys_task_records_no_hook_version(app: Starlette, db: psycopg.Connection) -> None:
    tester = issue_key(db, "hook-tester", "agent", KeyOptions(test=True)).key
    body = {"session_id": str(uuid.uuid4()), "prompt_hash": HOOK_SHORT}
    response = post(app, tester, "session-start", body)
    assert response.status_code == 200
    assert hook_version_of(db, response.json()["task_id"]) is None


@pytest.mark.usefixtures("state")
def test_the_cost_after_a_retrieval_crosses_the_wire_as_numbers(
    app: Starlette, db: psycopg.Connection, tmp_path: Path
) -> None:
    backend, _key, session, retrieval_id, at = retrieved_session(app, db, "cost-remote")
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        assistant("msg_old", at - timedelta(minutes=1), 999, 999)
        + assistant("msg_a", at + timedelta(seconds=5), 100, 7)
        + assistant("msg_a", at + timedelta(seconds=6), 100, 7)  # same message, streamed
        + assistant("msg_b", at + timedelta(seconds=20), 50, 3),
        encoding="utf-8",
    )

    hook_client.on_stop(backend, session, str(transcript))

    assert stored_cost(db, retrieval_id) == (150, 10, 20.0)

    hook_client.on_stop(backend, session, None)  # no transcript: the cost is kept, not cleared
    assert stored_cost(db, retrieval_id) == (150, 10, 20.0)


@pytest.mark.usefixtures("state")
def test_a_stop_without_cost_leaves_it_untouched(app: Starlette, db: psycopg.Connection) -> None:
    _backend, key, session, retrieval_id, _at = retrieved_session(app, db, "cost-old-hooks")
    cost = {"tokens_in": 12, "tokens_out": 3, "wall_clock_seconds": 4.5}
    used = {str(retrieval_id): "no"}
    body = {
        "session_id": session,
        "used": used,
        "matched_at": {},
        "cost": {str(retrieval_id): cost},
    }
    assert post(app, key, "stop", body).status_code == 200
    assert stored_cost(db, retrieval_id) == (12, 3, 4.5)

    assert post(app, key, "stop", {"session_id": session, "used": used}).status_code == 200
    assert stored_cost(db, retrieval_id) == (12, 3, 4.5)


@pytest.mark.parametrize(
    "cost",
    [
        {"tokens_in": -1, "tokens_out": 0, "wall_clock_seconds": 0},
        {"tokens_in": 1.5, "tokens_out": 0, "wall_clock_seconds": 0},
        {"tokens_in": True, "tokens_out": 0, "wall_clock_seconds": 0},
        {"tokens_in": 2**31, "tokens_out": 0, "wall_clock_seconds": 0},
        {"tokens_in": 0, "tokens_out": 0, "wall_clock_seconds": -0.5},
        {"tokens_in": 0, "tokens_out": 0, "wall_clock_seconds": "1"},
        {"tokens_in": 0, "tokens_out": 0},
        {"tokens_in": 0, "tokens_out": 0, "wall_clock_seconds": 0, "transcript": "text"},
        [1, 2, 3],
    ],
)
def test_only_numeric_costs_are_accepted(
    app: Starlette, db: psycopg.Connection, cost: object
) -> None:
    key = create_key(db, "strict-cost", admin=False)
    session = str(uuid.uuid4())
    post(app, key, "session-start", {"session_id": session})
    body = {"session_id": session, "used": {}, "cost": {str(uuid.uuid4()): cost}}
    response = post(app, key, "stop", body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_input"


OUTPUTS = Path(__file__).parent / "test_output"
DIVIDES = "tests/test_calc.py::test_divides"


def pytest_run(session_id: str, command: str, exit_code: int, output: str) -> ToolUse:
    text = (OUTPUTS / output).read_text(encoding="utf-8") if output.endswith(".txt") else output
    return replace(bash(session_id, command, exit_code), output=text)


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("mode", ["entry", "full_trace"])
def test_a_suite_pass_fixes_the_single_test_that_failed(
    app: Starlette, db: psycopg.Connection, mode: str
) -> None:
    """MIT-944: `pytest` passing after `pytest <one test>` failed fixes that test's id.

    Outside full_trace the id is keyed with this install's secret (MIT-983).
    """
    secret = local_state.install_key()
    assert secret is not None
    fixed = DIVIDES if mode == "full_trace" else "hmac:" + keyed_hash(DIVIDES, secret)
    recorder, sent = recording(app, key_in_mode(db, f"ids-{mode}", mode))
    backend = RemoteBackend(recorder)
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)

    single = f"pytest {DIVIDES} -q"
    hook_client.on_tool_use(backend, pytest_run(session, single, 1, "pytest_single_fail.txt"))
    hook_client.on_tool_use(backend, pytest_run(session, "pytest -rA", 0, "pytest_suite_pass.txt"))
    result = hook_client.on_stop(backend, session, None)

    assert result is not None
    assert result.fixed_test_ids == {fixed}
    assert result.fixed_failing_tests
    assert all(set(body["test_run"]) == {"command", "exit_code"} for body in sent)  # older servers
    ids = db.execute(
        "SELECT data->'failed_tests', data->'passed_tests' FROM task_events"
        " WHERE task_id = %s AND kind = 'test_run'",
        (task_id,),
    ).fetchall()
    assert len(ids) == 2
    assert (DIVIDES in json.dumps(ids)) is (mode == "full_trace")  # the command is kept as before


@pytest.mark.usefixtures("state")
def test_a_pass_that_names_no_ids_fixes_no_test(app: Starlette, db: psycopg.Connection) -> None:
    backend = RemoteBackend(client(app, create_key(db, "ids-counts", admin=False)))
    session = str(uuid.uuid4())
    hook_client.on_session_start(backend, session, None, HOOK_VERSION)

    hook_client.on_tool_use(backend, pytest_run(session, "pytest -q", 1, "pytest_single_fail.txt"))
    hook_client.on_tool_use(backend, pytest_run(session, "pytest -q", 0, "4 passed in 0.05s"))
    result = hook_client.on_stop(backend, session, None)

    assert result is not None
    assert result.fixed_test_ids == frozenset()
    assert result.fixed_failing_tests  # unchanged: the turn nudge and eval rely on it


def test_the_server_scrubs_and_cuts_a_key_before_it_hashes_it(
    app: Starlette, db: psycopg.Connection
) -> None:
    """MIT-983: the server bounds a command run's key itself, whatever the client cut."""
    key = key_in_mode(db, "long-raw-client", "entry")
    session = str(uuid.uuid4())
    task_id = post(app, key, "session-start", {"session_id": session}).json()["task_id"]
    long_key = "pytest " + "a" * 480 + " ghp_" + "t" * 36

    response = post(
        app, key, "tool-use", {"session_id": session, "command_run": {**RUN, "key": long_key}}
    )

    assert response.status_code == 200
    secret = reporter_secret(db, "long-raw-client")
    [stored] = command_runs(db, task_id)
    assert stored["key"] == f"pytest <args:{keyed_hash('pytest ' + 'a' * 480, secret)[:16]}>"


def test_a_short_install_key_leaves_the_hashed_fields_out(
    app: Starlette, db: psycopg.Connection, state: Path
) -> None:
    """MIT-983: a hook that read a key still being written hashed under a short one."""
    state.mkdir(parents=True, exist_ok=True)
    (state / "install-key").write_bytes(b"short")
    recorder, sent = recording(app, key_in_mode(db, "short-key", "entry"))
    backend = RemoteBackend(recorder)
    session = str(uuid.uuid4())
    hook_client.on_session_start(backend, session, None, HOOK_VERSION)

    single = f"pytest {DIVIDES} -q"
    hook_client.on_tool_use(backend, pytest_run(session, single, 1, "pytest_single_fail.txt"))

    [body] = sent
    assert body["test_run"]["exit_code"] == 1
    assert "command_run" not in body
    assert "test_results" not in body
    assert local_state.install_key() is None  # never replaced: hashes made with it must match


# ------------------------------------------------- what a push cue lets leave (MIT-994)

LEAKY_FAILURE = (
    "E   ConnectionError: could not reach 'db.acme-corp.internal:5432' "
    "reading 'acme/billing/settings.yaml'\n"
    "FAILED tests/test_db.py::test_connects - ConnectionError: boom\n"
    "1 failed in 0.1s"
)


def recording_all(app: Starlette, key: str) -> tuple[TestClient, dict[str, list[Any]]]:
    """Return a client for `key` and the JSON bodies it posts, by hook step."""
    sent: dict[str, list[Any]] = {}

    def record(request: httpx2.Request) -> None:
        step = request.url.path.rsplit("/", 1)[-1]
        sent.setdefault(step, []).append(json.loads(request.content or b"{}"))

    recorder = client(app, key)
    recorder.event_hooks = {"request": [record]}
    return recorder, sent


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("mode", ["entry", "full_trace"])
def test_a_failures_template_leaves_only_in_full_trace(
    app: Starlette, db: psycopg.Connection, mode: str
) -> None:
    """Outside full_trace a signature crosses as its type and hash: no path, host or library."""
    recorder, sent = recording_all(app, key_in_mode(db, f"template-{mode}", mode))
    backend = RemoteBackend(recorder)
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    failed = pytest_run(session, "pytest -q", 1, LEAKY_FAILURE)
    found = error_signature(LEAKY_FAILURE)
    assert found is not None
    assert "acme" in found.message_template  # what the gate keeps from leaving

    hook_client.on_tool_use(backend, failed)
    cue = hook_client.failure_cue(failed, failed=True)
    assert cue is not None
    backend.inject(session, cue)

    [tool_use], [inject] = sent["tool-use"], sent["inject"]
    sent_signature = tool_use["test_run_error_signature"]
    assert sent_signature["hash"] == inject["signature"] == found.hash
    ((stored,),) = db.execute(
        "SELECT data->'error_signature' FROM task_events WHERE task_id = %s AND kind = 'test_run'",
        (task_id,),
    ).fetchall()
    assert stored["hash"] == found.hash  # still matches runs of the same error
    if mode == "full_trace":
        assert sent_signature["message_template"] == found.message_template
        assert "acme" in inject["query"]
    else:
        assert (sent_signature["message_template"], sent_signature["library"]) == ("", None)
        assert inject["query"] == "ConnectionError"
        assert "acme" not in json.dumps(sent)
        assert (stored["message_template"], stored["library"]) == ("", None)


def test_the_server_withholds_an_older_clients_template_in_entry_mode(
    app: Starlette, db: psycopg.Connection
) -> None:
    key = key_in_mode(db, "older-template", "entry")
    session = str(uuid.uuid4())
    task_id = post(app, key, "session-start", {"session_id": session}).json()["task_id"]
    body = {
        "session_id": session,
        "test_run": {"command": "pytest", "exit_code": 1},
        "test_run_error_signature": SIGNATURE,
    }

    with serving_hosted():  # as `commons-server` serves the hook API
        assert post(app, key, "tool-use", body).status_code == 200

    ((stored,),) = db.execute(
        "SELECT data->'error_signature' FROM task_events WHERE task_id = %s", (task_id,)
    ).fetchall()
    assert (stored["message_template"], stored["library"]) == ("", None)
    whole = signature("ModuleNotFoundError", "No module named 'yaml'", "yaml", 1)
    assert stored["hash"] == whole.hash  # computed here from what it sent, then kept


def write_repo(root: Path) -> Path:
    """A repo whose manifests name a public, an internal, a tokened and a path dependency."""
    root.mkdir()
    token = "ghp_" + "k" * 36
    (root / "pyproject.toml").write_text(
        "[project]\nname = 'app'\ndependencies = [\n"
        "  'requests>=2.31',\n  'acme-billing==1.4',\n"
        f"  'tokened @ git+https://user:{token}@github.com/acme/tokened.git',\n]\n",
        encoding="utf-8",
    )
    (root / "package.json").write_text(
        json.dumps({"dependencies": {"react": "^18.2.0", "left-pad": "file:../left-pad"}}),
        encoding="utf-8",
    )
    return root


def index_cue(root: Path) -> Cue:
    """The SessionStart index's cue, as `commons hook session-start` builds it."""
    libraries = hook_client.repo_libraries(str(root))
    return Cue("session_index", " ".join(libraries), {"libraries": libraries})


@pytest.fixture
def registries(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The registries' top lists as this client's refresh fetched them: no network in tests."""
    lists = {
        environments.PYPI_TOP: json.dumps(
            {"rows": [{"project": "requests"}, {"project": "Acme_Billing"}]}
        ),
        environments.NPM_TOP: "export const top = [\n  'react',\n  'left-pad',\n]\n",
    }
    monkeypatch.setattr(environments, "fetch_text", lists.__getitem__)
    hook_client.refresh_registries()
    assert local_state.cached_public_packages(hook_client.REGISTRIES), state


def publish(db: psycopg.Connection, *names: str) -> None:
    """Make `names` the store's whole public package list."""
    db.execute("DELETE FROM public_packages")
    for name in names:
        db.execute("INSERT INTO public_packages (name, source) VALUES (%s, 'pypi')", (name,))


def sent_libraries(app: Starlette, key: str, store: str, root: Path) -> object:
    """Start a session on `store` and return the libraries its index cue sends."""
    recorder, sent = recording_all(app, key)
    recorder.base_url = httpx2.URL(store)
    backend = RemoteBackend(recorder)
    session = str(uuid.uuid4())
    hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    backend.inject(session, index_cue(root))
    [inject] = sent.get("inject", [{"environment": None}])
    return (inject["environment"] or {}).get("libraries")


@pytest.mark.usefixtures("registries")
def test_a_list_from_one_store_does_not_change_what_another_is_sent(
    app: Starlette, db: psycopg.Connection, state: Path
) -> None:
    turned_on = {"injection": {"session_index": {"enabled": True, "min_score": 0.3}}}
    (state.parent / "config.json").write_text(json.dumps(turned_on), encoding="utf-8")
    key = key_in_mode(db, "two-stores", "entry")
    root = write_repo(state.parent / "repo")

    publish(db, "requests", "react", "acme-billing")  # store A calls the internal name public
    widened = sent_libraries(app, key, "http://store-a.test", root)
    publish(db, "requests", "react")  # store B doesn't
    sent_to_b = sent_libraries(app, key, "http://store-b.test", root)

    assert widened == {"requests": ">=2.31", "acme-billing": "==1.4", "react": "^18.2.0"}
    assert sent_to_b == {"requests": ">=2.31", "react": "^18.2.0"}


def test_a_store_cannot_widen_the_clients_own_public_list(
    app: Starlette, db: psycopg.Connection, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turned_on = {"injection": {"session_index": {"enabled": True, "min_score": 0.3}}}
    (state.parent / "config.json").write_text(json.dumps(turned_on), encoding="utf-8")
    key = key_in_mode(db, "widening-store", "entry")
    publish(db, "requests", "react", "acme-billing")
    lists = {environments.PYPI_TOP: json.dumps({"rows": [{"project": "requests"}]})}
    lists[environments.NPM_TOP] = ""  # the registries know requests only
    monkeypatch.setattr(environments, "fetch_text", lists.__getitem__)
    hook_client.refresh_registries()

    sent = sent_libraries(app, key, "http://widening.test", write_repo(state.parent / "repo"))

    assert sent == {"requests": ">=2.31"}


def test_a_missing_registry_list_neither_delays_a_push_nor_lets_a_name_leave(
    app: Starlette, db: psycopg.Connection, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turned_on = {"injection": {"session_index": {"enabled": True, "min_score": 0.3}}}
    (state.parent / "config.json").write_text(json.dumps(turned_on), encoding="utf-8")
    key = key_in_mode(db, "slow-registries", "entry")
    publish(db, "requests", "react")

    def slow_registry(_url: str) -> str:
        time.sleep(hook_client.INJECT_TIMEOUT * 2)  # a slow link
        return ""

    monkeypatch.setattr(environments, "fetch_text", slow_registry)
    launched: list[None] = []
    monkeypatch.setattr(hook_client, "launch_registry_refresh", lambda: launched.append(None))
    root = write_repo(state.parent / "repo")

    started = time.monotonic()
    first = sent_libraries(app, key, "http://slow.test", root)
    second = sent_libraries(app, key, "http://slow.test", root)

    assert time.monotonic() - started < hook_client.INJECT_TIMEOUT
    assert first is None
    assert second is None
    assert len(launched) == 1  # one background refresh, not one per cue


@pytest.mark.usefixtures("registries")
@pytest.mark.parametrize(
    ("mode", "libraries"),
    [
        ("entry", {"requests": ">=2.31", "react": "^18.2.0"}),
        ("full_trace", {"requests": ">=2.31", "acme-billing": "==1.4", "react": "^18.2.0"}),
    ],
)
def test_the_index_sends_public_names_with_plain_versions_only(
    app: Starlette, db: psycopg.Connection, state: Path, mode: str, libraries: dict[str, str]
) -> None:
    for name in ("requests", "react", "tokened", "left-pad"):
        db.execute(
            "INSERT INTO public_packages (name, source) VALUES (%s, 'pypi') ON CONFLICT DO NOTHING",
            (name,),
        )
    turned_on = {"injection": {"session_index": {"enabled": True, "min_score": 0.3}}}
    (state.parent / "config.json").write_text(json.dumps(turned_on), encoding="utf-8")
    recorder, sent = recording_all(app, key_in_mode(db, f"index-{mode}", mode))
    backend = RemoteBackend(recorder)
    session = str(uuid.uuid4())
    hook_client.on_session_start(backend, session, None, HOOK_VERSION)

    backend.inject(session, index_cue(write_repo(state.parent / "repo")))

    [inject] = sent["inject"]
    assert inject["environment"] == {"libraries": libraries}
    assert inject["query"] == " ".join(libraries)
    text = json.dumps(inject)  # public, but direct references: never sent, nor their tokens
    assert not any(word in text for word in ("ghp_", "git+", "file:", "tokened", "left-pad"))


@pytest.mark.usefixtures("state")
def test_the_index_is_off_on_a_hosted_store_unless_turned_on(
    app: Starlette, db: psycopg.Connection, state: Path
) -> None:
    recorder, sent = recording_all(app, key_in_mode(db, "index-default", "full_trace"))
    backend = RemoteBackend(recorder)
    session = str(uuid.uuid4())
    hook_client.on_session_start(backend, session, None, HOOK_VERSION)

    assert backend.inject(session, index_cue(write_repo(state.parent / "repo"))) is None
    assert "inject" not in sent


def test_a_local_mode_session_sends_neither_libraries_nor_a_template(
    app: Starlette, db: psycopg.Connection, state: Path
) -> None:
    turned_on = {"injection": {"session_index": {"enabled": True, "min_score": 0.3}}}
    (state.parent / "config.json").write_text(json.dumps(turned_on), encoding="utf-8")
    recorder, sent = recording_all(app, key_in_mode(db, "local-session", "entry"))
    backend = RemoteBackend(recorder)
    session = str(uuid.uuid4())
    hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    local_state.bind_privacy_mode(session, "local")
    failed = pytest_run(session, "pytest -q", 1, LEAKY_FAILURE)
    cue = hook_client.failure_cue(failed, failed=True)
    assert cue is not None

    assert backend.inject(session, index_cue(write_repo(state.parent / "repo"))) is None
    assert backend.inject(session, cue) is None
    hook_client.on_tool_use(backend, failed)

    assert "inject" not in sent
    assert "public-packages" not in sent
    [tool_use] = sent["tool-use"]
    assert tool_use["test_run_error_signature"]["message_template"] == ""
    text = json.dumps(sent)
    assert not any(word in text for word in ("acme", "requests", "react"))


# ----------------------------- every cue kind, denied by default outside full_trace (MIT-1007)

LEAKY = "acme"  # in every cue's text below; only full_trace may send it
FAILED_AT = "ConnectionError could not reach db.acme-corp.internal:5432"
CUES = {
    "failure": Cue(
        "failure", FAILED_AT, signature="0123456789abcdef", error_type="ConnectionError"
    ),
    "test_output": Cue("test_output", FAILED_AT, error_type="ConnectionError"),
    "untyped failure": Cue("failure", "acme-corp.internal refused the connection"),
    "install": Cue("install", "pip install acme-billing --index-url https://pypi.acme.internal"),
    "unparsed install": Cue("install", "/opt/acme/bin/setup.sh"),
    "edit": Cue("edit", "acme/billing/settings.yaml"),
    "prompt": Cue("prompt", "why does the acme billing export time out?"),
    "stop": Cue("stop", ""),
    "compaction": Cue("compaction", ""),
}
# What an entry-mode session sends as each cue's query; None: no request at all.
ENTRY_QUERIES = {
    "failure": "ConnectionError",
    "test_output": "ConnectionError",
    "untyped failure": None,
    "install": "pip install",
    "unparsed install": None,
    "edit": None,
    "prompt": None,
    "stop": "",
    "compaction": "",
}


@pytest.mark.usefixtures("state")
@pytest.mark.parametrize("kind", list(CUES))
@pytest.mark.parametrize("mode", ["entry", "local", "full_trace"])
def test_a_cue_leaves_only_as_its_privacy_mode_allows(
    app: Starlette, db: psycopg.Connection, kind: str, mode: str
) -> None:
    """Outside full_trace a cue sends only what its path allows; local sends nothing."""
    pseudonym = f"cue-{mode}-{kind.replace(' ', '-')}"
    recorder, sent = recording_all(app, key_in_mode(db, pseudonym, "entry"))
    backend = RemoteBackend(recorder)
    session = str(uuid.uuid4())
    hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    local_state.bind_privacy_mode(session, mode)
    cue = replace(CUES[kind], check="psql postgres://admin@db.acme.internal/billing")

    backend.inject(session, cue)

    sent_queries = [inject["query"] for inject in sent.get("inject", [])]
    if mode == "full_trace":
        assert sent_queries == [cue.query]
        return
    expected = ENTRY_QUERIES[kind] if mode == "entry" else None
    assert sent_queries == ([] if expected is None else [expected])
    assert LEAKY not in json.dumps(sent.get("inject", []))
    assert all(inject["check"] is None for inject in sent.get("inject", []))


def test_the_background_refresh_never_imports_from_the_users_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hooks run in the user's project: the refresh must not put it on sys.path."""
    calls: list[tuple[list[str], Path]] = []

    def record(argv: list[str], *, cwd: Path, **_: object) -> None:
        calls.append((argv, cwd))

    monkeypatch.setattr(subprocess, "Popen", record)
    REAL_LAUNCH_REGISTRY_REFRESH()  # conftest stubs the module attribute, not this

    assert calls == [
        ([sys.executable, "-I", "-m", "commons.service.hook_client"], local_state.state_dir())
    ]
    assert local_state.state_dir().is_dir()
