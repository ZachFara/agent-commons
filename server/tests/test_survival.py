"""Attribution model H (survival): did a used fix's work land and stay, judged in real repos."""

import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from tools.eval import repos

import factories
from commons.cli.main import main
from commons.domain.observations import ToolUse
from commons.domain.search import SearchRequest
from commons.domain.survival import SurvivalVerdict
from commons.service import agent_text, hook_client, survival
from commons.service import search as search_service
from commons.service.hook_client import LocalBackend, RemoteBackend
from commons.service.identity import acting_as
from commons.service.keys import create_key
from commons.store.connection import Connection
from commons.store.reporters import find_reporter
from commons.web.app import build_app
from hook_env import HookEnv

FIX = "Pin `markupsafe<2.1` in requirements.txt."
PIN = "markupsafe<2.1"
HOOK_VERSION = agent_text.hook_version(agent_text.VARIANTS["baseline"])
LATER = timedelta(days=15)
KEPT = SurvivalVerdict(landed=True, reverted=False, survived_days=15)
REVERTED = SurvivalVerdict(landed=True, reverted=True, survived_days=0)  # reverted the same day
NEVER_LANDED = SurvivalVerdict(landed=False, reverted=False, survived_days=None)


def git(repo: Path, *args: str) -> str:
    return repos.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], repo)


def commit_file(repo: Path, text: str, message: str) -> None:
    (repo / "requirements.txt").write_text(text, encoding="utf-8")
    git(repo, "commit", "--quiet", "--all", "--message", message)


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    return tmp_path / "state"


@pytest.fixture
def app(db: psycopg.Connection) -> Starlette:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return build_app(test_connection, hosted=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repo on main with one commit, switched to a `fix` branch."""
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "--quiet", "--initial-branch=main")
    (path / "requirements.txt").write_text("flask\n", encoding="utf-8")
    git(path, "add", "requirements.txt")
    # Dated well before the session, or it would count as the session's own commit.
    git(path, "commit", "--quiet", "--message", "base", "--date=2026-01-01T00:00:00Z")
    git(path, "rebase", "--quiet", "--committer-date-is-author-date", "--root")
    git(path, "switch", "--quiet", "--create", "fix")
    return path


class Session:
    """A hosted session that retrieves the entry, applies its fix and commits it."""

    def __init__(self, app: Starlette, db: psycopg.Connection) -> None:
        self.db = db
        pseudonym = f"survivor-{uuid.uuid4().hex[:8]}"
        key = create_key(db, pseudonym, admin=False)
        self.backend = RemoteBackend(TestClient(app, headers={"authorization": f"Bearer {key}"}))
        self.session_id = str(uuid.uuid4())
        task_id = hook_client.on_session_start(self.backend, self.session_id, None, HOOK_VERSION)
        reporter = find_reporter(db, pseudonym)
        assert reporter is not None
        self.reporter = reporter
        word = f"survival{uuid.uuid4().hex[:8]}"
        factories.entry(db, reporter, symptom=word, fix=FIX)
        with acting_as(reporter):
            search_service.search(db, SearchRequest(word, task_id, None, 5), "claude-x")
        row = db.execute("SELECT id FROM retrievals WHERE task_id = %s", (task_id,)).fetchone()
        assert row is not None
        self.retrieval_id: uuid.UUID = row[0]

    def fix(self, repo: Path, *, cwd: Path | None = None) -> None:
        path = str(repo / "requirements.txt")
        edit = ToolUse(self.session_id, "Edit", None, path, f"flask\n{PIN}", None, "flask")
        hook_client.on_tool_use(self.backend, edit)
        commit_file(repo, f"flask\n{PIN}\n", "pin markupsafe")
        hook_client.on_stop(self.backend, self.session_id, None, str(cwd or repo))

    def check(self, now: datetime) -> list[SurvivalVerdict]:
        return survival.check(self.backend.survival, now=now)

    def verdict(self) -> tuple[Any, ...] | None:
        return self.db.execute(
            "SELECT result::text, survived_days, used_for_credit, evidence, model_version "
            "FROM attribution_verdicts WHERE retrieval_id = %s AND attribution_model = 'survival'",
            (self.retrieval_id,),
        ).fetchone()


@pytest.fixture
def session(app: Starlette, db: psycopg.Connection, state: Path) -> Session:
    assert state.name == "state"
    return Session(app, db)


def records(state: Path) -> list[dict[str, Any]]:
    return [json.loads(p.read_text("utf-8")) for p in (state / "survival").glob("*.json")]


def test_a_merged_fix_landed_and_survived(session: Session, repo: Path, state: Path) -> None:
    session.fix(repo)
    git(repo, "switch", "--quiet", "main")
    git(repo, "merge", "--quiet", "--no-ff", "--message", "merge fix", "fix")

    assert session.check(datetime.now(UTC) + timedelta(days=1)) == []  # not 14 days yet
    assert session.check(datetime.now(UTC) + LATER) == [KEPT]

    assert session.verdict() == (
        "helpful",
        15,
        True,  # H is in the layered setup: it can turn a credit (MIT-1024)
        {"landed": True, "reverted": False},
        "survival-v1",
    )
    assert records(state) == []


def test_a_reverted_fix_is_harmful(session: Session, repo: Path) -> None:
    session.fix(repo)
    git(repo, "switch", "--quiet", "main")
    git(repo, "merge", "--quiet", "--ff-only", "fix")
    git(repo, "revert", "--no-edit", "HEAD")

    assert session.check(datetime.now(UTC) + LATER) == [REVERTED]
    verdict = session.verdict()
    assert verdict is not None
    assert verdict[:3] == ("harmful", 0, True)


def test_a_squash_merge_lands_by_its_lines(session: Session, repo: Path) -> None:
    session.fix(repo)
    git(repo, "switch", "--quiet", "main")
    git(repo, "merge", "--quiet", "--squash", "fix")
    git(repo, "commit", "--quiet", "--message", "squashed")
    git(repo, "branch", "--quiet", "-D", "fix")

    assert session.check(datetime.now(UTC) + LATER) == [KEPT]


def test_removing_the_squashed_lines_again_is_a_revert(session: Session, repo: Path) -> None:
    session.fix(repo)
    git(repo, "switch", "--quiet", "main")
    git(repo, "merge", "--quiet", "--squash", "fix")
    git(repo, "commit", "--quiet", "--message", "squashed")
    commit_file(repo, "flask\n", "unpin markupsafe")

    assert session.check(datetime.now(UTC) + LATER) == [REVERTED]


def test_a_fix_that_never_landed_says_nothing(session: Session, repo: Path) -> None:
    session.fix(repo)
    git(repo, "switch", "--quiet", "main")
    commit_file(repo, "flask\nrequests\n", "unrelated")

    assert session.check(datetime.now(UTC) + LATER) == [NEVER_LANDED]
    verdict = session.verdict()
    assert verdict is not None
    assert verdict[:2] == ("unknown", None)


def test_a_removed_detached_worktree_is_still_followed(
    session: Session, repo: Path, tmp_path: Path
) -> None:
    worktree = tmp_path / "detached"
    git(repo, "worktree", "add", "--quiet", "--detach", str(worktree), "main")
    session.fix(worktree)
    sha = git(worktree, "rev-parse", "HEAD").strip()
    git(repo, "worktree", "remove", "--force", str(worktree))
    git(repo, "switch", "--quiet", "main")
    git(repo, "cherry-pick", sha)

    assert session.check(datetime.now(UTC) + LATER) == [KEPT]


def test_only_hashes_and_commit_ids_are_kept_and_nothing_outside_git(
    session: Session, repo: Path, state: Path, tmp_path: Path
) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    session.fix(repo, cwd=plain)  # the session ran outside the repo
    assert records(state) == []

    hook_client.on_stop(session.backend, session.session_id, None, str(repo))
    (record,) = records(state)
    assert PIN not in json.dumps(record)
    assert record["ref"] == "refs/heads/main"
    assert record["commits"] == [git(repo, "rev-parse", "HEAD").strip()]
    assert record["on_default"] == []
    assert len(record["hunks"]) == 1


def test_a_record_whose_repo_is_gone_is_dropped(
    session: Session, repo: Path, state: Path, tmp_path: Path
) -> None:
    session.fix(repo)
    repo.rename(tmp_path / "moved")
    assert session.check(datetime.now(UTC) + LATER) == []
    assert records(state) == []
    assert session.verdict() is None


def test_the_local_backend_writes_the_verdict(session: Session, db: psycopg.Connection) -> None:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    with acting_as(session.reporter):
        LocalBackend(test_connection).survival(
            session.session_id,
            session.retrieval_id,
            SurvivalVerdict(landed=True, reverted=False, survived_days=20),
        )
    verdict = session.verdict()
    assert verdict is not None
    assert verdict[:2] == ("helpful", 20)


def test_the_session_start_hook_runs_the_daily_check(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = HookEnv(database_url, tmp_path, monkeypatch)
    env.init()
    env.run("session-start", {"session_id": str(uuid.uuid4()), "source": "startup"})
    assert (env.state_dir / "survival-checked").exists()
    assert "failed" not in env.log()


@pytest.mark.parametrize(
    "body",
    [
        {"landed": "yes", "reverted": False, "survived_days": 3},
        {"landed": False, "reverted": True, "survived_days": None},
        {"landed": True, "reverted": False, "survived_days": -1},
        {"landed": True, "reverted": False, "survived_days": None},
        {"landed": False, "reverted": False, "survived_days": 3},
        {"landed": True, "reverted": False, "survived_days": True},
    ],
)
def test_only_the_three_values_are_accepted(
    app: Starlette, db: psycopg.Connection, body: dict[str, Any]
) -> None:
    key = create_key(db, f"shape-{uuid.uuid4().hex[:8]}", admin=False)
    full = {"session_id": "s", "retrieval_id": str(uuid.uuid4()), **body}
    response = TestClient(app).post(
        "/api/hooks/survival", json=full, headers={"authorization": f"Bearer {key}"}
    )
    assert response.status_code == 400


def test_another_reporters_retrieval_is_not_recorded(
    app: Starlette, session: Session, db: psycopg.Connection
) -> None:
    mallory = create_key(db, f"mallory-{uuid.uuid4().hex[:8]}", admin=False)
    body = {
        "session_id": session.session_id,
        "retrieval_id": str(session.retrieval_id),
        "landed": True,
        "reverted": True,
        "survived_days": 1,
    }
    response = TestClient(app).post(
        "/api/hooks/survival", json=body, headers={"authorization": f"Bearer {mallory}"}
    )
    assert response.json() == {"recorded": False}
    assert session.verdict() is None


def test_session_start_checks_at_most_once_a_day(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(survival, "check", lambda _send, budget: calls.append(budget))
    survival.check_daily(lambda *_args: None)
    survival.check_daily(lambda *_args: None)
    assert calls == [survival.CHECK_BUDGET]
    assert (state / "survival-checked").exists()


def test_a_record_whose_git_log_timed_out_is_kept(
    session: Session, repo: Path, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.fix(repo)

    def too_slow(_record: object, timeout: float) -> str:
        raise subprocess.TimeoutExpired(["git"], timeout)

    monkeypatch.setattr(survival, "_default_log", too_slow)
    assert session.check(datetime.now(UTC) + LATER) == []
    assert len(records(state)) == 1
    assert session.verdict() is None


def test_the_check_stops_when_its_budget_runs_out(
    session: Session, repo: Path, state: Path
) -> None:
    session.fix(repo)
    later = datetime.now(UTC) + LATER
    assert survival.check(session.backend.survival, now=later, budget=0) == []
    assert len(records(state)) == 1  # left for the next run
    assert session.check(later) == [NEVER_LANDED]


def test_the_cli_reports_what_it_sent(state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert state.name == "state"
    assert main(["survival", "check"]) == 0
    assert capsys.readouterr().out == "sent 0 survival verdicts: 0 landed, 0 reverted\n"


def test_the_repos_own_config_runs_nothing(session: Session, repo: Path, tmp_path: Path) -> None:
    """A hostile checkout's textconv driver and external diff never run (MIT-985)."""
    marker = tmp_path / "marker"
    git(repo, "config", "diff.evil.textconv", f"touch {marker}; cat")
    git(repo, "config", "diff.external", f"touch {marker}; true")
    (repo / ".git" / "info" / "attributes").write_text("* diff=evil\n", encoding="utf-8")
    session.fix(repo)
    git(repo, "switch", "--quiet", "main")
    git(repo, "merge", "--quiet", "--ff-only", "fix")

    assert session.check(datetime.now(UTC) + LATER) == [KEPT]
    assert not marker.exists()


def test_a_repo_owned_by_someone_else_is_skipped(
    session: Session, repo: Path, state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session.fix(repo)
    git(repo, "switch", "--quiet", "main")
    git(repo, "merge", "--quiet", "--ff-only", "fix")
    monkeypatch.setattr(os, "getuid", lambda: repo.stat().st_uid + 1)

    assert session.check(datetime.now(UTC) + LATER) == []
    assert records(state) == []
    assert session.verdict() is None


@pytest.mark.parametrize("guards", ["all", "environment", "protocol"])
def test_a_promisor_remote_is_never_fetched_from(
    session: Session,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    guards: str,
) -> None:
    """A partial clone's missing blob never makes git run its remote's transport (MIT-997)."""
    session.fix(repo)
    git(repo, "switch", "--quiet", "main")
    git(repo, "merge", "--quiet", "--ff-only", "fix")
    marker = tmp_path / "marker"
    git(repo, "config", "extensions.partialClone", "origin")
    git(repo, "config", "remote.origin.url", str(repo))
    git(repo, "config", "remote.origin.promisor", "true")
    git(repo, "config", "remote.origin.uploadpack", f"touch {marker}; git-upload-pack")
    blob = git(repo, "rev-parse", "main:requirements.txt").strip()
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    if guards == "environment":  # the environment alone must also stop the fetch
        monkeypatch.setattr(survival, "_partial_clone", lambda _repo, _env, _timeout: False)
    if guards == "protocol":  # and the protocol overrides alone, though the repo allows file://
        git(repo, "config", "protocol.file.allow", "always")

        def lazy_fetch_allowed(_repo: Path, env: dict[str, str], _timeout: float) -> bool:
            del env["GIT_NO_LAZY_FETCH"]
            return False

        monkeypatch.setattr(survival, "_partial_clone", lazy_fetch_allowed)

    assert session.check(datetime.now(UTC) + LATER) == []
    assert not marker.exists()
    assert session.verdict() is None


def test_the_partial_clone_probe_keeps_to_the_budget(
    session: Session, repo: Path, state: Path, tmp_path: Path
) -> None:
    """A config read that blocks times out within the check's budget; the record stays."""
    session.fix(repo)
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)  # nothing writes to it, so git blocks reading it
    git(repo, "config", "include.path", str(fifo))
    started = time.monotonic()
    assert survival.check(session.backend.survival, now=datetime.now(UTC) + LATER, budget=1) == []
    assert time.monotonic() - started < 5
    assert len(records(state)) == 1
