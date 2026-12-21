"""A full_trace session that touches code git blame gives to someone else is entry mode (MIT-1026).

Zach's note, section 5: full trace is opt-in, and nothing proprietary leaves without scrubbing.
Code another author wrote is not the user's to share in full, so the hook client checks blame
on every read and edit in full_trace, and drops the session to entry mode on the first hit.
"""

import subprocess
import uuid
from pathlib import Path
from typing import Any

import psycopg
import pytest
from starlette.applications import Starlette
from tools.eval import repos

from commons.domain.observations import ToolUse
from commons.service import hook_client, survival
from commons.service.hook_client import RemoteBackend, others_code
from commons.service.local_state import bind_store, bound_privacy_mode
from hook_env import HookEnv
from test_hosted_hooks import HOOK_VERSION, app, client, key_in_mode, post, state

__all__ = ["app", "state"]  # fixtures from test_hosted_hooks
ME = "me@example.com"
OTHER = "colleague@example.com"


def commit(repo: Path, email: str, *args: str) -> None:
    """Commit as `email`; --author, since git's own commit hooks set GIT_AUTHOR_EMAIL."""
    author = ["-c", "user.name=x", "-c", f"user.email={email}", "commit", f"--author=x <{email}>"]
    repos.run(["git", *author, "--quiet", *args], repo)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repo whose user is ME: mine.py is ME's alone, shared.py has a line by OTHER."""
    path = tmp_path / "repo"
    path.mkdir()
    repos.run(["git", "init", "--quiet"], path)
    repos.run(["git", "config", "user.email", ME], path)
    (path / "mine.py").write_text("a = 1\n", encoding="utf-8")
    (path / "shared.py").write_text("b = 1\n", encoding="utf-8")
    repos.run(["git", "add", "--all"], path)
    commit(path, ME, "--message", "mine")
    (path / "shared.py").write_text("b = 1\nc = 2\n", encoding="utf-8")
    commit(path, OTHER, "--all", "--message", "theirs")
    return path


def test_a_file_with_another_authors_line_is_others_code(repo: Path) -> None:
    assert others_code(repo / "shared.py")


def test_the_users_own_file_is_not_others_code_even_with_uncommitted_lines(repo: Path) -> None:
    (repo / "mine.py").write_text("a = 1\nnew = 3\n", encoding="utf-8")
    assert not others_code(repo / "mine.py")


def test_untracked_files_and_files_outside_a_repo_are_not_others_code(
    repo: Path, tmp_path: Path
) -> None:
    (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "loose.py").write_text("x = 1\n", encoding="utf-8")
    assert not others_code(repo / "new.py")
    assert not others_code(tmp_path / "loose.py")
    assert not others_code(tmp_path / "gone" / "missing.py")


def test_a_file_in_a_partial_clone_is_others_code(repo: Path) -> None:
    """Git won't blame in a partial clone, so nothing clears the file: a colleague's may hide."""
    repos.run(["git", "config", "remote.origin.promisor", "true"], repo)
    (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
    assert others_code(repo / "mine.py")
    assert others_code(repo / "new.py")


def test_blame_runs_no_program_the_repos_config_names(repo: Path, tmp_path: Path) -> None:
    """A downloaded checkout, or a .git/config the agent wrote, must not run code in the hook."""
    marker = tmp_path / "ran"
    for key in ("filter.evil.clean", "diff.evil.textconv", "core.fsmonitor"):
        repos.run(["git", "config", key, f"touch '{marker}'; cat"], repo)
    (repo / ".git" / "info" / "attributes").write_text("* filter=evil diff=evil\n", "utf-8")

    assert others_code(repo / "shared.py")
    assert not others_code(repo / "mine.py")
    assert not marker.exists()


def test_a_blame_that_runs_out_of_time_counts_as_others_code(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slow git must never leave a session in full_trace."""

    def slow(*_args: object, **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=10)

    monkeypatch.setattr(survival, "run_git", slow)
    assert others_code(repo / "mine.py")


@pytest.fixture
def env(database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HookEnv:
    hook_env = HookEnv(database_url, tmp_path, monkeypatch)
    hook_env.init(privacy="full_trace")
    return hook_env


def read(session_id: str, file: Path) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "hook_event_name": "PostToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": str(file)},
        "tool_response": {"type": "text", "file": {"filePath": str(file)}},
    }


def edit(session_id: str, file: Path) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "hook_event_name": "PostToolUse",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(file), "old_string": "a = 1", "new_string": "a = 2"},
        "tool_response": {},
    }


def task_mode(database_url: str, task_id: str) -> str:
    with psycopg.connect(database_url) as conn:
        row = conn.execute("SELECT privacy_mode::text FROM tasks WHERE id = %s", (task_id,))
        found = row.fetchone()
    assert found is not None
    return str(found[0])


def started(env: HookEnv) -> tuple[str, str]:
    session_id = str(uuid.uuid4())
    env.run("session-start", {"session_id": session_id, "source": "startup"})
    return session_id, env.task_id(session_id)


def test_reading_others_code_drops_a_full_trace_session_to_entry(env: HookEnv, repo: Path) -> None:
    session_id, task_id = started(env)
    assert task_mode(env.database_url, task_id) == "full_trace"

    assert env.run("post-tool-use", read(session_id, repo / "mine.py")) is None
    assert task_mode(env.database_url, task_id) == "full_trace"

    assert env.run("post-tool-use", read(session_id, repo / "shared.py")) is None
    assert task_mode(env.database_url, task_id) == "entry"
    assert bound_privacy_mode(session_id) == "entry"


def test_editing_others_code_drops_a_full_trace_session_to_entry(env: HookEnv, repo: Path) -> None:
    session_id, task_id = started(env)
    env.run("post-tool-use", edit(session_id, repo / "shared.py"))
    assert task_mode(env.database_url, task_id) == "entry"


def test_a_grep_of_others_code_drops_a_full_trace_session_to_entry(
    env: HookEnv, repo: Path
) -> None:
    """Grep shows lines of the file it searches; a folder's paths are not checked."""
    session_id, task_id = started(env)
    grep = {**read(session_id, repo), "tool_name": "Grep"}
    grep["tool_input"] = {"pattern": "b", "path": str(repo)}
    env.run("post-tool-use", grep)
    assert task_mode(env.database_url, task_id) == "full_trace"

    grep["tool_input"] = {"pattern": "b", "path": str(repo / "shared.py")}
    env.run("post-tool-use", grep)
    assert task_mode(env.database_url, task_id) == "entry"


def test_a_notebook_edit_of_others_code_drops_a_full_trace_session_to_entry(
    env: HookEnv, repo: Path
) -> None:
    session_id, task_id = started(env)
    notebook = {
        **read(session_id, repo),
        "tool_name": "NotebookEdit",
        "tool_input": {"notebook_path": str(repo / "shared.py"), "new_source": "x = 1"},
    }
    env.run("post-tool-use", notebook)
    assert task_mode(env.database_url, task_id) == "entry"


def test_a_session_in_another_mode_never_runs_blame(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    hook_env = HookEnv(database_url, tmp_path, monkeypatch)
    hook_env.init(privacy="entry")
    session_id, task_id = started(hook_env)

    blamed: list[Path] = []
    monkeypatch.setattr(hook_client, "others_code", blamed.append)
    hook_env.run("post-tool-use", read(session_id, repo / "shared.py"))
    assert blamed == []
    assert task_mode(database_url, task_id) == "entry"


@pytest.mark.usefixtures("state")
def test_a_hosted_full_trace_session_drops_to_entry_on_the_server_too(
    app: Starlette, db: psycopg.Connection, repo: Path
) -> None:
    key = key_in_mode(db, "blamed-hosted", "full_trace")
    backend = RemoteBackend(client(app, key))
    session = str(uuid.uuid4())
    bind_store(session, ("https://commons.example", key))
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    use = ToolUse(session, "Read", None, str(repo / "shared.py"), None, None)

    hook_client.on_tool_use(backend, use)

    assert bound_privacy_mode(session) == "entry"
    row = db.execute("SELECT privacy_mode::text FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert row == ("entry",)


@pytest.mark.parametrize("mode", ["entry", "local"])
def test_the_server_only_ever_lowers_full_trace(
    app: Starlette, db: psycopg.Connection, mode: str
) -> None:
    """The step can't raise a task's mode: anything but full_trace stays as it is."""
    key = key_in_mode(db, f"lower-{mode}", "full_trace")
    session = str(uuid.uuid4())
    task_id = post(app, key, "session-start", {"session_id": session}).json()["task_id"]
    db.execute("UPDATE tasks SET privacy_mode = %s WHERE id = %s", (mode, task_id))

    assert post(app, key, "drop-to-entry", {"session_id": session}).status_code == 200

    row = db.execute("SELECT privacy_mode::text FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert row == (mode,)
