"""The eval's capture condition (MIT-947): fork a finished session at each stored recovery."""

import json
import re
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb
from tools.eval import runner
from tools.eval.scenarios import SCENARIOS

from commons.service import capture
from commons.store.models import model_id
from commons.store.reporters import upsert_reporter
from commons.store.tasks import start_task

RESULT = json.loads(
    (Path(__file__).parent / "fixtures" / "capture_fork_result.json").read_text(encoding="utf-8")
)


def stored_recovery(url: str, session_id: str, attempts: int = 2) -> uuid.UUID:
    passed = datetime.now(UTC)
    with psycopg.connect(url) as conn:
        reporter = upsert_reporter(conn, "eval-agent", "entry")  # the fork proposes as it
        task_id = start_task(conn, session_id, reporter, None)
        row = conn.execute(
            "INSERT INTO recoveries (task_id, check_kind, check_key_hash, matched_by, attempts, "
            "first_failed_at, passed_at, command_length, flaky, searched, subagent, "
            "capture_status) VALUES (%s, 'test', 'h', 'command_key', %s, %s, %s, 6, false, "
            "false, false, 'pending') RETURNING id",
            (task_id, attempts, passed - timedelta(minutes=5), passed),
        ).fetchone()
    assert row
    recovery_id: uuid.UUID = row[0]
    return recovery_id


def test_a_session_is_forked_at_its_recovery_and_the_forks_proposal_graded(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = SCENARIOS["multi-turn-retry-then-timezone"]
    session_id = str(uuid.uuid4())
    recovery_id = stored_recovery(database_url, session_id)
    project = tmp_path / "project"
    project.mkdir()
    session = runner.Session(scenario, "c", 0, project, tmp_path / "site", database_url)
    calls: list[tuple[list[str], object]] = []

    def fake_claude(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs["env"]))
        prompt = command[command.index("-p") + 1]
        found = re.search(r"Use task_id (\S+) ", prompt)
        assert found
        with psycopg.connect(database_url) as conn:
            author = upsert_reporter(conn, "eval-agent", "entry")
            conn.execute(
                "INSERT INTO entries (symptom, environment, cause, fix, domains, created_by, "
                "created_by_model, task_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    "fetch retries ignored: TransientError raised at once",
                    Jsonb({"libraries": {"netkit": "2.0.1"}}),
                    "retries= is no longer read; the transport's option is.",
                    "Pass retries to the transport.",
                    ["python"],
                    author,
                    model_id(conn, "sonnet"),
                    found[1],
                ),
            )
        events = [{"type": "system", "session_id": "fork"}, RESULT]
        return subprocess.CompletedProcess(command, 0, "\n".join(map(json.dumps, events)), "")

    monkeypatch.setattr(subprocess, "run", fake_claude)

    events, [found] = runner.capture_forks(
        session, tmp_path, "sonnet", [{"session_id": session_id}], hooks=True
    )

    [(command, env)] = calls
    assert command[:2] == ["claude", "--fork-session"]
    assert command[command.index("--resume") + 1] == session_id
    assert isinstance(env, dict)
    assert env["COMMONS_FORK"] == "1"
    assert set(capture.FORK_FLAGS) <= set(command)
    assert not {"--allowedTools", "--permission-mode", "--setting-sources"} & set(command)
    settings = json.loads(Path(command[command.index("--settings") + 1]).read_text("utf-8"))
    assert settings["permissions"] == {
        "allow": ["mcp__commons__commons_search", "mcp__commons__propose", "mcp__commons__report"]
    }
    assert settings["hooks"]  # the session's own settings are kept
    mcp = json.loads(Path(command[command.index("--mcp-config") + 1]).read_text("utf-8"))
    assert list(mcp["mcpServers"]) == ["commons"]
    assert events[-1] == RESULT
    assert found.status == "captured"
    assert found.cost["cache_read_input_tokens"] == 18508
    [proposal] = found.proposals
    assert (proposal.on_topic, proposal.cause_right) == (True, True)
    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            "SELECT capture_status::text FROM recoveries WHERE id = %s", (recovery_id,)
        ).fetchone()
    assert row == ("captured",)


def test_a_capture_session_counts_one_fixed_failure_as_a_recovery(tmp_path: Path) -> None:
    """The written scenarios are solved at the first fix, which the default of two ignores."""
    env, _settings, _mcp = runner.session_files(
        tmp_path,
        "postgresql://unused",
        "baseline",
        hooks=True,
        commons=runner.commons_config(capture=True),
    )
    config = json.loads(Path(env["COMMONS_CONFIG"]).read_text(encoding="utf-8"))
    assert config["capture"] == {"min_failures": 1, "trigger": "off"}  # the runner forks


@pytest.mark.parametrize(("capture_session", "forked"), [(False, 0), (True, 1)])
def test_the_eval_forks_recoveries_with_the_sessions_min_attempts(
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    capture_session: bool,
    forked: int,
) -> None:
    """As claim_forks does: min_attempts defaults to min_failures, 1 in a capture session."""
    session_id = str(uuid.uuid4())
    stored_recovery(database_url, session_id, attempts=1)
    scenario = SCENARIOS["multi-turn-retry-then-timezone"]
    project = tmp_path / "project"
    project.mkdir()
    session = runner.Session(
        scenario, "c", 0, project, tmp_path / "site", database_url, capture=capture_session
    )
    monkeypatch.setattr(capture, "run", lambda *_args, **_kwargs: "declined")

    _events, found = runner.capture_forks(
        session, tmp_path, "sonnet", [{"session_id": session_id}], hooks=True
    )

    assert len(found) == forked
