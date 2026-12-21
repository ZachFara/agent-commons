import json
import stat
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest

from commons.privacy.keyed import keyed_hash
from commons.service.local_state import install_key, spool_path
from hook_env import HookEnv

TOKEN = "ghp_" + "t" * 36


@pytest.fixture
def env(database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HookEnv:
    hook_env = HookEnv(database_url, tmp_path, monkeypatch)
    hook_env.init()
    return hook_env


@pytest.fixture
def session(env: HookEnv) -> tuple[str, str]:
    """Start a session; return (session_id, task_id)."""
    session_id = str(uuid.uuid4())
    env.run("session-start", {"session_id": session_id, "source": "startup"})
    return session_id, env.task_id(session_id)


def bash(session_id: str, command: str, stdout: str = "ok") -> dict[str, Any]:
    return {
        "session_id": session_id,
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": command, "description": "x"},
        "tool_response": {"stdout": stdout, "stderr": "", "interrupted": False},
    }


def bash_failed(
    session_id: str, command: str, error: str, *, interrupted: bool = False
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "hook_event_name": "PostToolUseFailure",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "error": error,
        "is_interrupt": interrupted,
    }


def events(
    database_url: str, task_id: str, kinds: tuple[str, ...] = ("test_run", "file_change")
) -> list[tuple[str, dict[str, Any]]]:
    """The task's events of these kinds; every Bash call's command_run is left out by default."""
    with psycopg.connect(database_url) as conn:
        rows = conn.execute(
            "SELECT kind::text, data FROM task_events WHERE task_id = %s "
            "AND kind::text = ANY(%s) ORDER BY created_at",
            (task_id, list(kinds)),
        ).fetchall()
    return [(kind, untimed(kind, data)) for kind, data in rows]


def command_runs(database_url: str, task_id: str) -> list[dict[str, Any]]:
    return [data for _, data in events(database_url, task_id, ("command_run",))]


def untimed(kind: str, data: dict[str, Any]) -> dict[str, Any]:
    """The event without the hook's time of a run, which every run must carry."""
    if kind in {"test_run", "command_run"}:
        assert datetime.fromisoformat(data.pop("at")).tzinfo is not None
    return data


def reporter_key(database_url: str, task_id: str) -> bytes:
    """The secret the store keys this task's hashes with (MIT-983)."""
    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            "SELECT r.hash_key FROM tasks t JOIN reporters r ON r.id = t.reporter_id "
            "WHERE t.id = %s",
            (task_id,),
        ).fetchone()
    assert row is not None
    return bytes(row[0])


def hashed_key(secret: bytes, kept: str, key: str) -> str:
    """A command key as stored outside full_trace: `kept` words, then the keyed hash of `key`."""
    return f"{kept} <args:{keyed_hash(key, secret)[:16]}>"


def spool(session_id: str) -> list[dict[str, Any]]:
    path = spool_path(session_id)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_test_runs_record_exit_codes(
    env: HookEnv, session: tuple[str, str], database_url: str
) -> None:
    session_id, task_id = session
    env.run("post-tool-use", bash(session_id, "uv run pytest -q"))
    env.run("post-tool-use-failure", bash_failed(session_id, "npm test", "Exit code 2\nFAIL"))
    env.run(
        "post-tool-use-failure",
        bash_failed(session_id, "pytest", "Interrupted", interrupted=True),
    )
    env.run("post-tool-use", bash(session_id, "ls -la"))

    assert events(database_url, task_id) == [
        ("test_run", {"command": "uv run pytest -q", "exit_code": 0}),
        ("test_run", {"command": "npm test", "exit_code": 2}),
    ]
    assert [r["command"] for r in spool(session_id)] == [
        "uv run pytest -q",
        "npm test",
        "pytest",
        "ls -la",
    ]


def test_a_background_start_is_unknown_and_a_timeout_failed(
    env: HookEnv, session: tuple[str, str], database_url: str
) -> None:
    """MIT-1040: `run_in_background` returns at start; a timed-out call failed (124)."""
    session_id, task_id = session
    started = bash(session_id, "npm run build", "Command running in background")
    started["tool_input"]["run_in_background"] = True
    env.run("post-tool-use", started)
    env.run("post-tool-use-failure", bash_failed(session_id, "npm run build", "Command timed out"))

    assert [run["exit_code"] for run in command_runs(database_url, task_id)] == [None, 124]


def test_a_piped_test_run_is_judged_by_its_summary_not_the_pipe(
    env: HookEnv, session: tuple[str, str], database_url: str
) -> None:
    """Found by tools/agent_eval.py: 210 of 210 sessions ran `pytest -q 2>&1 | tail -n`."""
    session_id, task_id = session
    piped = "uv run pytest -q 2>&1 | tail -20"
    env.run("post-tool-use", bash(session_id, piped, "FAILED t.py::x\n1 failed in 0.1s"))
    env.run("post-tool-use", bash(session_id, piped, "2 passed in 0.1s"))
    env.run("post-tool-use", bash(session_id, piped, ""))  # no summary: not recorded

    named = {
        "failed_tests": ["hmac:" + keyed_hash("t.py::x", reporter_key(database_url, task_id))],
        "passed_tests": [],
        "tests_truncated": False,
    }
    assert events(database_url, task_id) == [
        ("test_run", {"command": piped, "exit_code": 1, **named}),
        ("test_run", {"command": piped, "exit_code": 0}),
    ]
    assert "failed in" not in json.dumps(spool(session_id))  # output is never kept


def test_edits_are_spooled_locally_and_only_hashed_in_the_store(
    env: HookEnv, session: tuple[str, str], database_url: str
) -> None:
    session_id, task_id = session
    for tool_input, tool in [
        ({"file_path": "/Users/jdoe/a.py", "old_string": "x", "new_string": "pin<2.1"}, "Edit"),
        ({"file_path": "/Users/jdoe/b.txt", "content": "beta"}, "Write"),
        (
            {
                "file_path": "/Users/jdoe/c.py",
                "edits": [{"new_string": "one"}, {"new_string": "two"}],
            },
            "MultiEdit",
        ),
    ]:
        env.run(
            "post-tool-use",
            {"session_id": session_id, "tool_name": tool, "tool_input": tool_input},
        )

    stored = events(database_url, task_id)
    assert [kind for kind, _ in stored] == ["file_change"] * 3
    assert all(set(data) == {"path_sha256", "content_sha256"} for _, data in stored)
    assert "jdoe" not in json.dumps(stored)
    records = spool(session_id)
    assert [r["text"] for r in records if "text" in r] == ["pin<2.1", "beta", "one\ntwo"]
    assert [r["removed"] for r in records if "removed" in r] == ["x"]
    path = spool_path(session_id)
    assert path.parent == env.state_dir / "sessions"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_secrets_are_scrubbed_everywhere(
    env: HookEnv, session: tuple[str, str], database_url: str
) -> None:
    session_id, task_id = session
    env.run("post-tool-use", bash(session_id, f"GITHUB_TOKEN={TOKEN} pytest"))
    ((_, data),) = events(database_url, task_id)
    assert data["command"] == "GITHUB_TOKEN=[REDACTED:github_token] pytest"
    assert TOKEN not in json.dumps(spool(session_id))


def test_configured_test_runners_count(
    env: HookEnv, session: tuple[str, str], database_url: str, tmp_path: Path
) -> None:
    config = tmp_path / "config.json"
    settings = json.loads(config.read_text(encoding="utf-8"))
    config.write_text(json.dumps({**settings, "test_runners": [r"\./check\.sh"]}), encoding="utf-8")
    session_id, task_id = session
    env.run("post-tool-use", bash(session_id, "./check.sh && git status"))
    assert [kind for kind, _ in events(database_url, task_id)] == ["test_run"]
    (run,) = command_runs(database_url, task_id)
    secret = reporter_key(database_url, task_id)
    assert (run["key"], run["is_test"]) == (hashed_key(secret, "check.sh", "check.sh"), True)


# Every Bash call as a command run with a normalized key (MIT-942).

PROJECT = "/Users/jdoe/app"
INTENT = "Run the auth tests for jdoe"
PASSING = f"cd {PROJECT} && API_TOKEN={TOKEN} uv run pytest {PROJECT}/tests/a.py -q 2>&1 | tail -5"
FAILING = f"cd {PROJECT} && npm run build --color=always > /tmp/build-1a2b3c4.log"


def described(payload: dict[str, Any], description: str = INTENT) -> dict[str, Any]:
    """The payload with the agent's description of the command and the session's cwd."""
    tool_input = {**payload["tool_input"], "description": description}
    return {**payload, "tool_input": tool_input, "cwd": PROJECT}


def started(env: HookEnv) -> tuple[str, str]:
    session_id = str(uuid.uuid4())
    env.run("session-start", {"session_id": session_id, "source": "startup"})
    return session_id, env.task_id(session_id)


def test_every_bash_call_is_a_command_run_and_the_raw_command_stays_local(
    env: HookEnv, database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    session_id, task_id = started(env)
    env.run("post-tool-use", described(bash(session_id, PASSING, "1 passed in 0.1s")))
    env.run("post-tool-use-failure", described(bash_failed(session_id, FAILING, "Exit code 1")))
    env.run("post-tool-use-failure", bash_failed(session_id, "ls", "Interrupted", interrupted=True))

    # Entry mode (MIT-983): the program, a subcommand, a keyed hash; no description or its hash.
    secret = reporter_key(database_url, task_id)
    runs = command_runs(database_url, task_id)
    words = [run.pop("description_words", None) for run in runs]  # keyed hashes (MIT-946)
    assert words[0] == words[1]
    assert (len(words[0]), words[2]) == (6, None)
    # Keyed with this install's key in every mode (MIT-1033): a test run's scopes, a non-test
    # run's target (its key without options), every run's setup.
    ours = install_key()
    assert ours is not None
    hashes = [{k: run.pop(k) for k in ("setup", "target", "scopes") if k in run} for run in runs]
    assert hashes[0]["scopes"] == [
        [keyed_hash(f"pytest\0\0{target}", ours)[:16] for target in ("", "tests", "tests/a.py")]
    ]
    assert hashes[1]["target"] == keyed_hash("npm run build", ours)[:16]
    assert [sorted(found) for found in hashes] == [
        ["scopes", "setup"],
        ["setup", "target"],
        ["setup"],  # `ls` is no check, so it has no changed versions
    ]
    assert runs == [
        {
            "key": hashed_key(secret, "pytest", "pytest tests/a.py"),
            "key_version": 3,
            "exit_code": 0,
            "is_test": True,
        },
        {
            "key": hashed_key(secret, "npm run", "npm run build"),
            "key_version": 3,
            "exit_code": 1,
            "is_test": False,
        },
        {
            "key": hashed_key(secret, "ls", "ls"),
            "key_version": 3,
            "exit_code": None,
            "is_test": False,
        },
    ]
    with psycopg.connect(database_url) as conn:
        rows = json.dumps(
            conn.execute(
                "SELECT data FROM task_events WHERE task_id = %s AND kind = 'command_run'",
                (task_id,),
            ).fetchall()
        )
    for private in ("jdoe", "auth tests", TOKEN, "API_TOKEN", "tail", "build-1a2b"):
        assert private not in rows
    records = [r for r in spool(session_id) if "command" in r]
    assert [r.get("description") for r in records] == [INTENT, INTENT, None]
    assert records[1]["command"] == FAILING.replace("jdoe", "<user>")  # scrubbed, but whole
    assert "failed" not in env.log()


def test_full_trace_keeps_the_redacted_description(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = HookEnv(database_url, tmp_path, monkeypatch)
    env.init(privacy="full_trace")
    session_id, task_id = started(env)

    env.run("post-tool-use", described(bash(session_id, "make lint"), f"lint with {TOKEN}"))

    (run,) = command_runs(database_url, task_id)
    assert run["description"] == "lint with [REDACTED:github_token]"
    assert run["key"] == "make lint"


def test_tool_use_outside_a_known_session_reaches_no_task(env: HookEnv, database_url: str) -> None:
    env.run("post-tool-use", bash("never-started", "pytest"))
    with psycopg.connect(database_url) as conn:
        rows = conn.execute(
            "SELECT count(*) FROM task_events e JOIN tasks t ON t.id = e.task_id "
            "WHERE t.session_id = 'never-started'"
        ).fetchone()
    assert rows == (0,)
    assert "failed" not in env.log()


# Context7 doc lookups (MIT-622). Payloads follow the query-docs tool schema; no live
# Context7 session confirmed what Claude Code sends.

SENTINEL = "SENTINEL-tool-response-5c1f"


def query_docs(
    session_id: str, tool_input: dict[str, Any], server: str = "claude_ai_Context7"
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "hook_event_name": "PostToolUse",
        "tool_name": f"mcp__{server}__query-docs",
        "tool_input": tool_input,
        "tool_response": [{"type": "text", "text": f"# Next.js docs {SENTINEL}"}],
        "tool_use_id": "toolu_01",
    }


def lookups(database_url: str, task_id: str) -> list[tuple[Any, ...]]:
    with psycopg.connect(database_url) as conn:
        return conn.execute(
            "SELECT library_id, version, query, privacy_mode::text, excluded FROM doc_lookups "
            "WHERE task_id = %s ORDER BY created_at",
            (task_id,),
        ).fetchall()


@pytest.mark.parametrize(
    ("key", "server"),
    [
        ("libraryId", "claude_ai_Context7"),
        ("context7CompatibleLibraryID", "context7"),
        ("libraryId", "plugin_context7_context7"),
    ],
)
def test_a_query_docs_call_stores_one_lookup(
    env: HookEnv, session: tuple[str, str], database_url: str, key: str, server: str
) -> None:
    session_id, task_id = session
    tool_input = {key: "/vercel/next.js/v16.2.9", "query": "app router"}

    assert env.run("post-tool-use", query_docs(session_id, tool_input, server)) is None

    assert lookups(database_url, task_id) == [("/vercel/next.js", "v16.2.9", None, "entry", False)]
    assert not spool_path(session_id).exists()
    assert "failed" not in env.log()


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [
        ("mcp__claude_ai_Context7__resolve-library-id", {"libraryName": "Next.js", "query": "q"}),
        ("mcp__memory__search", {"libraryId": "/vercel/next.js", "query": "q"}),
        ("mcp__context7__query-docs", {"libraryId": "vercel/next.js", "query": "q"}),
        ("mcp__context7__query-docs", {"libraryId": "/vercel/next.js/v1/extra", "query": "q"}),
        ("mcp__context7__query-docs", {"libraryId": "/vercel/next js", "query": "q"}),
        ("mcp__context7__query-docs", {"libraryId": "/a/" + "b" * 300, "query": "q"}),
        ("mcp__context7__query-docs", {"libraryId": 7, "query": "q"}),
        ("mcp__context7__query-docs", {"query": "q"}),
    ],
)
def test_other_calls_and_bad_ids_store_nothing(
    env: HookEnv, session: tuple[str, str], database_url: str, tool: str, tool_input: object
) -> None:
    session_id, task_id = session
    payload = {"session_id": session_id, "tool_name": tool, "tool_input": tool_input}

    assert env.run("post-tool-use", payload) is None

    assert lookups(database_url, task_id) == []
    assert events(database_url, task_id) == []
    assert "failed" not in env.log()


def test_the_tool_response_is_never_kept(
    env: HookEnv, session: tuple[str, str], database_url: str
) -> None:
    session_id, task_id = session
    env.run("post-tool-use", query_docs(session_id, {"libraryId": "/a/b", "query": "q"}))

    path = spool_path(session_id)
    assert not path.exists() or SENTINEL not in path.read_text(encoding="utf-8")
    with psycopg.connect(database_url) as conn:
        rows = conn.execute(
            "SELECT to_jsonb(d)::text FROM doc_lookups d WHERE task_id = %s", (task_id,)
        ).fetchall()
    assert len(rows) == 1
    assert SENTINEL not in rows[0][0]
    assert events(database_url, task_id) == []


def test_full_trace_keeps_the_redacted_query(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = HookEnv(database_url, tmp_path, monkeypatch)
    env.init(privacy="full_trace")
    session_id = str(uuid.uuid4())
    env.run("session-start", {"session_id": session_id, "source": "startup"})
    task_id = env.task_id(session_id)
    tool_input = {"libraryId": "/mongodb/docs", "query": f"auth with {TOKEN}"}

    env.run("post-tool-use", query_docs(session_id, tool_input))

    assert lookups(database_url, task_id) == [
        ("/mongodb/docs", "", "auth with [REDACTED:github_token]", "full_trace", False)
    ]


PYTEST_FAILURE = (
    "E       ModuleNotFoundError: No module named 'yaml'\n\n"
    "/Users/jdoe/proj/tests/test_config.py:3: ModuleNotFoundError\n"
    "1 failed in 0.12s"
)


def test_a_failed_test_run_carries_its_error_signature_not_its_output(
    env: HookEnv, session: tuple[str, str], database_url: str
) -> None:
    session_id, task_id = session
    error = f"Exit code 1\n{PYTEST_FAILURE}\n{TOKEN}"
    env.run("post-tool-use-failure", bash_failed(session_id, "uv run pytest -q", error))
    piped = "uv run pytest -q 2>&1 | tail -5"
    env.run("post-tool-use", bash(session_id, piped, PYTEST_FAILURE))  # masked exit code
    env.run("post-tool-use", bash(session_id, "uv run pytest -q", "1 passed in 0.1s"))

    (_, first), (_, second), (_, passed) = events(database_url, task_id)
    signature = first.pop("error_signature")
    assert signature == second.pop("error_signature")
    assert signature["error_type"] == "ModuleNotFoundError"
    assert signature["message_template"] == "No module named 'yaml'"
    assert signature["library"] == "yaml"
    assert first == {"command": "uv run pytest -q", "exit_code": 1}
    assert "error_signature" not in passed
    stored = json.dumps(events(database_url, task_id)) + json.dumps(spool(session_id))
    assert "jdoe" not in stored
    assert TOKEN not in stored


def hashed(secret: bytes, test_id: str) -> str:
    return "hmac:" + keyed_hash(test_id, secret)


def test_test_ids_come_from_a_failures_error_text_and_a_cut_output(
    env: HookEnv, session: tuple[str, str], database_url: str
) -> None:
    """A failed Bash call's output is in `error`; a long one is cut and marked truncated.

    The run carries its test ids and its error signature side by side (MIT-944, MIT-943).
    """
    session_id, task_id = session
    outputs = Path(__file__).parent / "test_output"
    failed = "Exit code 1\n" + (outputs / "pytest_single_fail.txt").read_text(encoding="utf-8")
    env.run("post-tool-use-failure", bash_failed(session_id, "pytest -q", failed))
    long = (outputs / "pytest_v_long.txt").read_text(encoding="utf-8")
    env.run("post-tool-use", bash(session_id, "pytest -v 2>&1 | tail", long))

    (_, first), (_, second) = events(database_url, task_id)
    secret = reporter_key(database_url, task_id)
    assert first.pop("error_signature")["error_type"] == "AssertionError"
    assert first == {
        "command": "pytest -q",
        "exit_code": 1,
        "failed_tests": [hashed(secret, "tests/test_calc.py::test_divides")],
        "passed_tests": [],
        "tests_truncated": False,
    }
    assert second["exit_code"] == 1  # the summary, as before
    assert second["failed_tests"] == [hashed(secret, "tests/test_many.py::test_row[117]")]
    assert hashed(secret, "tests/test_many.py::test_row[119]") in second["passed_tests"]
    assert second["tests_truncated"] is True


def test_the_install_key_is_made_once_and_only_this_user_reads_it(env: HookEnv) -> None:
    """MIT-983: the secret keyed hashes use never leaves the machine."""
    first = install_key()
    assert first is not None
    assert len(first) == 32
    assert install_key() == first
    path = env.state_dir / "install-key"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in env.state_dir.iterdir() if p.name.startswith("install-key")] == [
        "install-key"
    ]
