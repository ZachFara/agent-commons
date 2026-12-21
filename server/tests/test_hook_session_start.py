import json
import uuid
from pathlib import Path

import psycopg
import pytest

from commons.domain.errors import NotPermittedError
from commons.service import agent_text, hooks
from commons.service.identity import acting_as
from commons.service.local_state import bound_store
from commons.store.reporters import upsert_reporter
from hook_env import HookEnv


@pytest.fixture
def env(database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HookEnv:
    return HookEnv(database_url, tmp_path, monkeypatch)


def task_row(database_url: str, task_id: str) -> tuple[object, ...] | None:
    with psycopg.connect(database_url) as conn:
        return conn.execute(
            "SELECT t.session_id, t.privacy_mode, m.name, r.pseudonym FROM tasks t "
            "JOIN reporters r ON r.id = t.reporter_id LEFT JOIN models m ON m.id = t.model_id "
            "WHERE t.id = %s",
            (task_id,),
        ).fetchone()


def test_session_start_creates_a_task_and_shows_nothing_without_an_index(
    env: HookEnv, database_url: str
) -> None:
    env.init(privacy="full_trace")
    session = str(uuid.uuid4())
    # the note: SessionStart shows the dependency index "or nothing"; no task id line (MIT-1022)
    assert env.run("session-start", {"session_id": session, "source": "startup"}) is None
    task_id = env.task_id(session)
    assert task_row(database_url, task_id) == (session, "full_trace", None, env.pseudonym)


def test_the_agent_driven_variant_still_shows_the_task_id(
    env: HookEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMMONS_INSTRUCTIONS_VARIANT", agent_text.AGENT_DRIVEN)
    env.init()
    session = str(uuid.uuid4())
    output = env.run("session-start", {"session_id": session, "source": "startup"})
    assert output is not None
    context = output["hookSpecificOutput"]["additionalContext"]
    assert context.startswith(agent_text.SESSION_START.format(task_id=env.task_id(session)))


def test_resume_keeps_the_task_and_records_a_model(env: HookEnv, database_url: str) -> None:
    env.init()
    session = str(uuid.uuid4())
    env.run("session-start", {"session_id": session, "source": "startup"})
    first = env.task_id(session)
    env.run("session-start", {"session_id": session, "source": "resume", "model": "claude-x-1"})
    env.run("session-start", {"session_id": session, "source": "compact"})
    assert env.task_id(session) == first
    row = task_row(database_url, first)
    assert row is not None
    assert row[2] == "claude-x-1"


def hook_version_of(database_url: str, task_id: str) -> tuple[object, ...] | None:
    with psycopg.connect(database_url) as conn:
        return conn.execute(
            "SELECT v.hash, v.label, v.surfaces, v.kind::text FROM tasks t "
            "JOIN prompt_versions v ON v.id = t.hook_prompt_version_id WHERE t.id = %s",
            (task_id,),
        ).fetchone()


def test_session_start_records_the_hook_version_with_its_surfaces(
    env: HookEnv, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMMONS_INSTRUCTIONS_VARIANT", "baseline")
    env.init()
    session = str(uuid.uuid4())
    env.run("session-start", {"session_id": session, "source": "startup"})
    expected = agent_text.hook_version(agent_text.VARIANTS["baseline"])
    assert expected.surfaces == {}  # the baseline hooks show only pushes (MIT-1022)
    assert hook_version_of(database_url, env.task_id(session)) == (
        expected.hash,
        expected.label,
        expected.surfaces,
        "hooks",
    )


def test_an_agent_driven_session_records_its_start_line(
    env: HookEnv, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMMONS_INSTRUCTIONS_VARIANT", agent_text.AGENT_DRIVEN)
    env.init()
    session = str(uuid.uuid4())
    output = env.run("session-start", {"session_id": session, "source": "startup"})
    expected = agent_text.hook_version(agent_text.VARIANTS[agent_text.AGENT_DRIVEN])
    assert expected.surfaces is not None
    version = hook_version_of(database_url, env.task_id(session))
    assert version == (expected.hash, expected.label, expected.surfaces, "hooks")
    assert expected.surfaces["start_line"] in json.dumps(output)


def test_a_resumed_session_takes_the_newer_hook_version(
    env: HookEnv, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMMONS_INSTRUCTIONS_VARIANT", "baseline")
    env.init()
    session = str(uuid.uuid4())
    env.run("session-start", {"session_id": session, "source": "startup"})
    first = env.task_id(session)
    monkeypatch.setenv("COMMONS_INSTRUCTIONS_VARIANT", "nudge")
    env.run("session-start", {"session_id": session, "source": "resume"})
    version = hook_version_of(database_url, first)
    assert version is not None
    assert version[0] == agent_text.hook_version(agent_text.VARIANTS["nudge"]).hash


def test_without_identity_the_hook_is_silent(env: HookEnv) -> None:
    assert env.run("session-start", {"session_id": "s"}) is None
    assert "session-start skipped: No reporter identity" in env.log()


@pytest.mark.parametrize(
    "payload", ["not json", "[1, 2]", '{"source": "startup"}', '{"session_id": 7}']
)
def test_bad_payloads_never_break_the_session(env: HookEnv, payload: str) -> None:
    env.init()
    assert env.run("session-start", payload) is None
    assert "session-start hook failed" in env.log()
    assert "Traceback" in env.log()


def test_a_session_belongs_to_one_reporter(db: psycopg.Connection) -> None:
    alice = upsert_reporter(db, "alice-session", "entry")
    mallory = upsert_reporter(db, "mallory-session", "entry")
    session = str(uuid.uuid4())
    with acting_as(alice):
        hooks.session_start(db, session, None)
    with acting_as(mallory):
        with pytest.raises(NotPermittedError):
            hooks.session_start(db, session, None)
        hooks.record_tool_use(db, session, {"command": "pytest", "exit_code": 0}, None)
        assert hooks.retrievals_to_judge(db, session) == []
        assert hooks.finish_turn(db, session, "m", {}) is None
    events = db.execute(
        "SELECT count(*) FROM task_events e JOIN tasks t ON t.id = e.task_id "
        "WHERE t.session_id = %s",
        (session,),
    ).fetchone()
    assert events == (0,)


@pytest.mark.parametrize(("source", "store"), [("compact", "local"), ("clear", "local")])
def test_compact_and_clear_keep_the_store_the_session_started_with(
    env: HookEnv, tmp_path: Path, source: str, store: str
) -> None:
    """Audit 2026-10-31: SessionStart also fires on compact and clear, and re-bound the session
    to the machine's new store while its MCP server (still running) kept the old one."""
    env.init()
    session = str(uuid.uuid4())
    env.run("session-start", {"session_id": session, "source": "startup"})
    config = tmp_path / "config.json"
    switched = {**json.loads(config.read_text()), "server": "https://x.example", "key": "ac_x"}
    config.write_text(json.dumps(switched))

    env.run("session-start", {"session_id": session, "source": source})

    assert bound_store(session) == {"store": store, "privacy_mode": "entry"}  # mode: MIT-1026


def test_resume_binds_to_the_store_the_restarted_mcp_server_uses(
    env: HookEnv, tmp_path: Path
) -> None:
    env.init()
    session = str(uuid.uuid4())
    env.run("session-start", {"session_id": session, "source": "startup"})
    config = tmp_path / "config.json"
    switched = {**json.loads(config.read_text()), "server": "https://x.example", "key": "ac_x"}
    config.write_text(json.dumps(switched))

    env.run("session-start", {"session_id": session, "source": "resume"})

    # the privacy mode bound at startup stays through the resume (MIT-1038)
    expected = {"store": "https://x.example", "key": "ac_x", "privacy_mode": "entry"}
    assert bound_store(session) == expected
