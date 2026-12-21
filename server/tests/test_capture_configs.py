"""Capture configs (MIT-948): the allow-list, the hash, per-session randomization, the table."""

import json
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import psycopg
import pytest
from starlette.testclient import TestClient

from commons.domain.errors import InvalidInputError
from commons.domain.recoveries import (
    CAPTURE_RECORD_FIELDS,
    CaptureConfig,
    capture_config,
    capture_record,
    capture_record_hash,
)
from commons.service import agent_text, capture, hook_client
from commons.service.hook_client import LocalBackend
from commons.service.hooks import capture_settings
from commons.store.connection import Connection
from commons.web import app as web
from test_capture import HOOK_VERSION, RESULT, configure, connection, fork_proposing, recover

RANDOMIZED = {
    "trigger": "fork",
    "randomize": True,
    "configs": [{"min_failures": 2}, {"min_failures": 3, "window_minutes": 30}],
}


def test_the_record_keeps_only_allow_listed_fields() -> None:
    raw = {
        "min_failures": 2,
        "window_minutes": 60,
        "trigger_type": "fork",
        "model": None,  # unset: left out, as if absent
        "enabled": True,
        "max_forks_per_day": 5,
        "cwd": "/Users/jdoe/secret-project",
        "note": "free text from a config",
    }

    assert capture_record(raw) == {"min_failures": 2, "window_minutes": 60, "trigger_type": "fork"}


def test_a_sessions_settings_hold_only_named_fields_and_versions() -> None:
    record = capture_settings(CaptureConfig(trigger="fork", model="claude-sonnet-4-5"))

    assert set(record) == set(CAPTURE_RECORD_FIELDS)
    assert record["capture_prompt_version"] == agent_text.capture_version().hash
    assert record["trigger_type"] == "fork"
    assert "model" not in capture_settings(CaptureConfig())  # the session's own model
    # MIT-1031: the stated-intent step is recorded, so setups with it off hash apart
    off = capture_settings(CaptureConfig(match_description=False))
    assert (record["match_description"], off["match_description"]) == (True, False)
    assert capture_record_hash(off) != capture_record_hash(capture_settings(CaptureConfig()))


def test_the_hash_is_canonical_and_stable() -> None:
    record = {"min_failures": 2, "window_minutes": 60, "trigger_type": "off"}
    reordered = dict(reversed(record.items()))

    assert capture_record_hash(record) == capture_record_hash(reordered)
    # Pinned: a change here regroups every stored config.
    assert capture_record_hash(record) == (
        "68e8f6315adb0898b63c565cf869410f8c3290c1334a8767c1434d303727e1fb"
    )
    assert capture_record_hash(record | {"min_failures": 3}) != capture_record_hash(record)


def test_each_session_gets_the_same_variant_every_time() -> None:
    config = capture_config(RANDOMIZED)
    sessions = [str(uuid.uuid4()) for _ in range(200)]

    first = [config.for_session(session) for session in sessions]
    again = [capture_config(json.loads(json.dumps(RANDOMIZED))).for_session(s) for s in sessions]

    assert first == again
    assert set(first) == set(config.variants)  # both get sessions
    assert min(Counter(first).values()) > 60
    assert config.variants[1] == CaptureConfig(
        min_failures=3, window_minutes=30, trigger="fork", min_attempts=3
    )
    assert capture_config({"trigger": "fork"}).for_session("s") == CaptureConfig(trigger="fork")


@pytest.mark.parametrize(
    "bad",
    [
        {"randomize": "yes"},
        {"randomize": True},
        {"randomize": True, "configs": []},
        {"randomize": True, "configs": [{"max_forks_per_day": 9}]},
        {"randomize": True, "configs": [{"model": "/Users/jdoe/model"}]},
        {"randomize": True, "configs": ["fork"]},
    ],
    ids=["not-bool", "no-configs", "empty", "unrecorded-key", "path-as-model", "not-object"],
)
def test_a_malformed_randomization_is_refused(bad: dict[str, object]) -> None:
    with pytest.raises(InvalidInputError):
        capture_config(bad)


# ----------------------------------------------------------------- recorded on the task, end to end


@pytest.fixture
def local(
    db: psycopg.Connection, reporter: uuid.UUID, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> LocalBackend:
    del reporter
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(capture, "launch", lambda _recovery_id, _session_id, _cwd: None)
    return LocalBackend(connection(db))


def task_config(db: psycopg.Connection, task_id: uuid.UUID) -> tuple[object, ...]:
    row = db.execute(
        "SELECT capture_config, capture_config_hash FROM tasks WHERE id = %s", (task_id,)
    ).fetchone()
    assert row
    return tuple(row)


def test_stop_records_the_sessions_assigned_config_and_a_fork_entry_copies_it(
    local: LocalBackend, db: psycopg.Connection, reporter: uuid.UUID, tmp_path: Path
) -> None:
    configure(tmp_path, **RANDOMIZED)
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(local, session, None, HOOK_VERSION)
    recover(local, session, failures=3)

    hook_client.on_stop(local, session, None, str(tmp_path))

    assigned = capture_config(RANDOMIZED).for_session(session)
    record, digest = task_config(db, task_id)
    assert record == capture_settings(assigned)
    assert digest == capture_record_hash(capture_settings(assigned))
    # Every matching switch and the fork threshold are recorded too (MIT-1033).
    assert (record["matching"], record["min_attempts"]) == (assigned.steps(), assigned.min_attempts)
    [(recovery_id,)] = db.execute(
        "SELECT id FROM recoveries WHERE task_id = %s", (task_id,)
    ).fetchall()
    execute, _ = fork_proposing(db, reporter, propose=True, output=json.dumps(RESULT))
    claimed = capture.Claimed(recovery_id, session)
    assert capture.run(local, claimed, str(tmp_path), execute=execute) == "captured"
    entry = db.execute(
        "SELECT e.capture_config, e.capture_config_hash FROM entries e "
        "JOIN recoveries r ON r.captured_entry_id = e.id WHERE r.id = %s",
        (recovery_id,),
    ).fetchone()
    assert entry == (record, digest)

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    overview = TestClient(web.build_app(test_connection)).get("/").text
    row = overview.split(f'data-capture-config="{digest}"')[1].split("</tr>")[0]
    for name, count in (("recoveries", 1), ("forks", 1), ("proposals", 1), ("approved", 0)):
        assert f'data-count="{name}">{count}<' in row
    assert f"min_failures={assigned.min_failures}" in row


def test_a_later_stop_records_a_changed_config(
    local: LocalBackend, db: psycopg.Connection, tmp_path: Path
) -> None:
    session = str(uuid.uuid4())
    task_id = hook_client.on_session_start(local, session, None, HOOK_VERSION)
    hook_client.on_stop(local, session, None, str(tmp_path))
    before = task_config(db, task_id)
    assert before[0] == capture_settings(CaptureConfig())

    configure(tmp_path, min_failures=4)
    hook_client.on_stop(local, session, None, str(tmp_path))

    record, digest = task_config(db, task_id)
    assert digest != before[1]
    assert isinstance(record, dict)
    assert record["min_failures"] == 4


def test_switching_a_matching_step_off_records_a_config_of_its_own() -> None:
    off = capture_config({"matching": {"command_variants": False}})
    assert capture_settings(off)["matching"] == off.steps()
    assert capture_record_hash(capture_settings(off)) != capture_record_hash(
        capture_settings(CaptureConfig())
    )
    variant = capture_config({"randomize": True, "configs": [{"matching": {"bash_edits": False}}]})
    assert "bash_edits" not in variant.variants[0].matching
