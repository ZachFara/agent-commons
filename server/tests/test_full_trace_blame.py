"""A full_trace session that touches code git blame gives to someone else is entry mode (MIT-1026).

Zach's note, section 5: full trace is opt-in, and nothing proprietary leaves without scrubbing.
Code another author wrote is not the user's to share in full, so the hook client checks blame
on every read and edit in full_trace, and drops the session to entry mode on the first hit.
"""

import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx2
import psycopg
import pytest
from starlette.applications import Starlette
from tools.eval import repos

from commons.domain.observations import ToolUse
from commons.service import hook_client, survival
from commons.service.hook_client import RemoteBackend, others_code
from commons.service.local_state import (
    bind_lower_privacy_mode,
    bind_privacy_mode,
    bind_store,
    bound_privacy_mode,
    drop_to_entry_owed,
    owe_drop_to_entry,
)
from hook_env import HookEnv
from test_hosted_hooks import HOOK_VERSION, app, client, key_in_mode, post, state

__all__ = ["app", "state"]  # fixtures from test_hosted_hooks
ME = "me@example.com"
OTHER = "colleague@example.com"


def commit(repo: Path, email: str, *args: str) -> None:
    """Commit as `email`; --author, since git's own commit hooks set GIT_AUTHOR_EMAIL."""
    author = ["-c", "user.name=x", "-c", f"user.email={email}", "commit", f"--author=x <{email}>"]
    repos.run(["git", *author, "--quiet", *args], repo)


CASE_INSENSITIVE = Path(__file__.upper()).exists() and Path(__file__.lower()).exists()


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


def test_a_tracked_file_whose_blame_fails_is_others_code(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A blame that fails clears nothing (MIT-1038): only git listing the file untracked does."""
    (repo / "staged.py").write_text("x = 1\n", encoding="utf-8")
    repos.run(["git", "add", "staged.py"], repo)  # in the index, not in HEAD: blame fails
    (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
    assert others_code(repo / "staged.py")
    assert not others_code(repo / "new.py")

    def failing(file: Path, _env: dict[str, str]) -> "subprocess.CompletedProcess[str]":
        return subprocess.CompletedProcess(["git", "blame", file.name], 128, "", "fatal")

    monkeypatch.setattr(hook_client, "_blame", failing)
    assert others_code(repo / "mine.py")
    assert not others_code(repo / "new.py")


def test_a_wrongly_cased_name_of_a_tracked_file_is_others_code(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a case-insensitive disk `MINE.py` opens the tracked `mine.py`: never "untracked"."""

    def failing(file: Path, _env: dict[str, str]) -> "subprocess.CompletedProcess[str]":
        return subprocess.CompletedProcess(["git", "blame", file.name], 128, "", "fatal")

    monkeypatch.setattr(hook_client, "_blame", failing)
    assert others_code(repo / "MINE.py")


def test_a_wrongly_cased_name_of_others_code_out_of_the_index_is_others_code(repo: Path) -> None:
    """`git rm --cached` leaves the colleague's lines in HEAD; `SHARED.py` must still blame them."""
    repos.run(["git", "rm", "--cached", "--quiet", "shared.py"], repo)
    assert others_code(repo / "shared.py")
    assert others_code(repo / "SHARED.py")


def test_a_repo_that_makes_blame_fail_cannot_clear_others_code(repo: Path) -> None:
    """A repo's own config can break blame; the colleague's lines in HEAD still count."""
    repos.run(["git", "config", "blame.ignoreRevsFile", "nonexistent"], repo)
    repos.run(["git", "rm", "--cached", "--quiet", "shared.py"], repo)
    assert others_code(repo / "shared.py")
    (repo / "new.py").write_text("x = 1\n", encoding="utf-8")
    assert not others_code(repo / "new.py")


@pytest.mark.skipif(not CASE_INSENSITIVE, reason="the disk is case-sensitive")
def test_a_wrongly_cased_name_of_an_untracked_file_is_cleared(repo: Path) -> None:
    (repo / "untracked.py").write_text("x = 1\n", encoding="utf-8")
    assert not others_code(repo / "UNTRACKED.py")


def test_a_repo_whose_top_level_another_user_owns_is_others_code(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ownership is the repo's top level, not the file's folder (MIT-1038)."""
    (repo / "sub").mkdir()
    (repo / "sub" / "mine.py").write_text("a = 1\n", encoding="utf-8")
    repos.run(["git", "add", "--all"], repo)
    commit(repo, ME, "--message", "sub")
    assert not others_code(repo / "sub" / "mine.py")

    monkeypatch.setattr(survival, "_owned", lambda path: Path(path) != repo.resolve())
    assert others_code(repo / "sub" / "mine.py")


def test_a_symlink_is_judged_by_its_target_in_the_targets_repo(repo: Path, tmp_path: Path) -> None:
    """An untracked link in the user's repo to a colleague's file is the colleague's (MIT-1038)."""
    mine = tmp_path / "mine"
    mine.mkdir()
    repos.run(["git", "init", "--quiet"], mine)
    repos.run(["git", "config", "user.email", ME], mine)
    (mine / "theirs.py").symlink_to(repo / "shared.py")
    (mine / "folder").symlink_to(repo)
    (mine / "own.py").symlink_to(repo / "mine.py")
    (tmp_path / "loose.py").write_text("x = 1\n", encoding="utf-8")
    (mine / "loose.py").symlink_to(tmp_path / "loose.py")

    assert others_code(mine / "theirs.py")
    assert others_code(mine / "folder" / "shared.py")
    assert not others_code(mine / "own.py")
    assert not others_code(mine / "loose.py")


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


@pytest.mark.usefixtures("state")
def test_the_drop_to_entry_is_owed_until_the_server_takes_it_and_survives_a_resume(
    app: Starlette, db: psycopg.Connection, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost drop POST never leaves the session full_trace, here or on the server (MIT-1038)."""
    key = key_in_mode(db, "blamed-offline", "full_trace")
    backend = RemoteBackend(client(app, key))
    session = str(uuid.uuid4())
    bind_store(session, ("https://commons.example", key))
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)

    def unreachable(_self: RemoteBackend, _session_id: str) -> None:
        msg = "down"
        raise httpx2.ConnectError(msg)

    with monkeypatch.context() as offline:
        offline.setattr(RemoteBackend, "drop_to_entry", unreachable)
        with pytest.raises(httpx2.ConnectError):
            hook_client.on_tool_use(
                backend, ToolUse(session, "Read", None, str(repo / "shared.py"), None, None)
            )
        assert bound_privacy_mode(session) == "entry"
        assert drop_to_entry_owed(session)
        # a resume binds the store afresh; the server still says full_trace
        bind_store(session, ("https://commons.example", key))
        with pytest.raises(httpx2.ConnectError):
            hook_client.on_session_start(backend, session, None, HOOK_VERSION)
        assert bound_privacy_mode(session) == "entry"

    row = db.execute("SELECT privacy_mode::text FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert row == ("full_trace",)
    hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    row = db.execute("SELECT privacy_mode::text FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert row == ("entry",)
    assert not drop_to_entry_owed(session)
    assert bound_privacy_mode(session) == "entry"


@pytest.mark.usefixtures("state")
def test_an_owed_drop_goes_with_the_next_tool_call(
    app: Starlette, db: psycopg.Connection, repo: Path
) -> None:
    key = key_in_mode(db, "blamed-retry", "full_trace")
    backend = RemoteBackend(client(app, key))
    session = str(uuid.uuid4())
    bind_store(session, ("https://commons.example", key))
    task_id = hook_client.on_session_start(backend, session, None, HOOK_VERSION)
    bind_privacy_mode(session, "entry")
    owe_drop_to_entry(session, owed=True)

    hook_client.on_tool_use(
        backend, ToolUse(session, "Read", None, str(repo / "mine.py"), None, None)
    )

    row = db.execute("SELECT privacy_mode::text FROM tasks WHERE id = %s", (task_id,)).fetchone()
    assert row == ("entry",)
    assert not drop_to_entry_owed(session)


@pytest.mark.parametrize(
    ("stored", "started", "bound"),
    [
        (None, "full_trace", "full_trace"),
        ("entry", "full_trace", "entry"),
        ("local", None, "local"),
        ("full_trace", "entry", "entry"),
        ("full_trace", None, "entry"),
    ],
)
def test_a_session_start_never_binds_above_the_stored_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stored: str | None,
    started: str | None,
    bound: str,
) -> None:
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path))
    session = str(uuid.uuid4())
    if stored is not None:
        bind_privacy_mode(session, stored)
    bind_lower_privacy_mode(session, started)
    assert bound_privacy_mode(session) == bound
