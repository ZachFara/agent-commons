"""Attribution model D, counterfactual replay (MIT-961): sampling, transcripts, scratch, grading."""

import json
import os
import socket
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from tools.eval import repos

import factories
from commons.cli.main import main
from commons.domain.commands import command_key
from commons.domain.errors import InvalidInputError
from commons.domain.replay import (
    Candidate,
    FileEdit,
    Line,
    ReplayConfig,
    apply_edit,
    arm_copy,
    check_command,
    choose,
    drawn,
    edits_before,
    injection_index,
    replay_config,
    tampered,
    verdict,
    without_index,
)
from commons.privacy.redaction import scrub
from commons.service import replay, sandbox
from commons.service.capture import Connect, Execute
from commons.store.connection import Connection
from commons.store.models import model_id
from commons.store.replays import candidates

TESTS = Path(__file__).parent
RESULT = (TESTS / "fixtures" / "capture_fork_result.json").read_text(encoding="utf-8")
NOW = datetime.now(UTC)
CHECK = "import sys; sys.exit(open('settings.ini').read().strip() != 'region = zq-7741')"
FIXED = "region = zq-7741\n"
NOTES = ("notes.txt", "tried eu-west\n")  # a file the session wrote before the entry


def git(repo: Path, *args: str) -> str:
    return repos.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], repo)


def stamp(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------- config and sampling


def test_replay_is_off_unless_configured() -> None:
    assert replay_config(None) == ReplayConfig(max_per_day=0)
    assert replay_config({"max_per_day": 3, "model": "claude-haiku-5-5"}) == ReplayConfig(
        max_per_day=3, model="claude-haiku-5-5"
    )
    bad: object
    for bad in (
        [],
        {"max_per_day": -1},
        {"max_per_day": True},
        {"budget_tokens_per_day": "lots"},
        {"max_turns": 0},
        {"model": "--dangerously-skip-permissions"},
        {"cost": 1},
    ):
        with pytest.raises(InvalidInputError):
            replay_config(bad)


def undrawn(count: int) -> list[uuid.UUID]:
    """Return ids the random share doesn't take, so only their reasons choose them."""
    found: list[uuid.UUID] = []
    while len(found) < count:
        if not drawn(candidate := uuid.uuid4()):
            found.append(candidate)
    return found


def test_the_sample_takes_disputed_then_poisoned_then_high_impact_newest_first() -> None:
    old, new = NOW - timedelta(days=2), NOW
    ids = undrawn(5)
    pool = [
        Candidate(ids[0], frozenset({"high_impact"}), new),
        Candidate(ids[1], frozenset({"disputed"}), old),
        Candidate(ids[2], frozenset({"poisoned", "high_impact"}), old),
        Candidate(ids[3], frozenset(), new),  # no reason and not drawn: never taken
        Candidate(ids[4], frozenset({"disputed"}), new),
    ]

    assert choose(pool, 10) == [
        (ids[4], ("disputed",)),
        (ids[1], ("disputed",)),
        (ids[2], ("poisoned", "high_impact")),
        (ids[0], ("high_impact",)),
    ]
    assert choose(pool, 2) == [(ids[4], ("disputed",)), (ids[1], ("disputed",))]
    assert choose(pool, 0) == []
    assert choose(pool, -1) == []


def test_a_small_random_share_is_taken_with_no_other_reason() -> None:
    ids = [uuid.uuid4() for _ in range(2000)]
    taken = choose([Candidate(i, frozenset(), NOW) for i in ids], 2000)
    assert 0.02 < len(taken) / len(ids) < 0.08
    assert all(reasons == ("random",) for _, reasons in taken)
    assert {i for i, _ in taken} == {
        i for i, _ in choose([Candidate(i, frozenset(), NOW) for i in ids], 2000)
    }


def add_retrieval(
    db: psycopg.Connection, reporter: uuid.UUID, entry: uuid.UUID, task: uuid.UUID | None = None
) -> uuid.UUID:
    task = task or uuid.uuid4()
    db.execute(
        "INSERT INTO tasks (id, session_id, reporter_id, privacy_mode) "
        "VALUES (%s, %s, %s, 'entry') ON CONFLICT DO NOTHING",
        (task, str(uuid.uuid4()), reporter),
    )
    return factories.insert(
        db,
        "retrievals",
        {
            "entry_id": entry,
            "reporter_id": reporter,
            "model_id": model_id(db, "claude-opus-5-5"),
            "task_id": task,
            "path": "failure",
            "rank_position": 1,
            "score_at_retrieval": 0.5,
            "created_at": NOW,
        },
    )


def test_candidates_carry_their_reasons(db: psycopg.Connection, reporter: uuid.UUID) -> None:
    def retrieval(entry: uuid.UUID, task: uuid.UUID | None = None) -> uuid.UUID:
        return add_retrieval(db, reporter, entry, task)

    plain = factories.entry(db, reporter)
    disputed = retrieval(plain)
    factories.insert(
        db, "outcomes", {"retrieval_id": disputed, "used": "yes", "outcome": "tests_passed"}
    )
    db.execute(
        "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version, "
        "result) VALUES (%s, 'event_rule', 'v1', 'harmful')",
        (disputed,),
    )
    risky = factories.entry(
        db, reporter, risk_report={"scanned": True, "findings": [{"kind": "pipe_to_shell"}]}
    )
    poisoned = retrieval(risky)
    popular = factories.entry(db, reporter)
    shown = [retrieval(popular) for _ in range(10)]
    task = uuid.uuid4()
    first, again = retrieval(plain, task), retrieval(plain, task)
    replayed = retrieval(plain)
    db.execute(
        "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version) "
        "VALUES (%s, 'replay', 'replay-v1')",
        (replayed,),
    )
    withheld = retrieval(plain)
    db.execute("UPDATE retrievals SET injected = false WHERE id = %s", (withheld,))
    deleted = factories.entry(db, reporter)
    gone = retrieval(deleted)
    db.execute(
        "UPDATE entries SET deleted_at = now(), symptom = '', cause = '', fix = '' WHERE id = %s",
        (deleted,),
    )

    found = {item.retrieval_id: item.reasons for item in candidates(db, NOW)}

    assert found[disputed] == {"disputed"}
    assert found[poisoned] == {"poisoned"}
    assert all(found[item] == {"high_impact"} for item in shown)
    assert (first in found) != (again in found)  # one per task and entry: the pair's key
    assert replayed not in found
    assert withheld not in found
    assert gone not in found


def test_a_verdict_one_model_could_not_judge_is_no_dispute(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    unjudged = add_retrieval(db, reporter, factories.entry(db, reporter))
    factories.insert(
        db, "outcomes", {"retrieval_id": unjudged, "used": "yes", "outcome": "unknown"}
    )
    db.execute(
        "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version, "
        "result) VALUES (%s, 'event_rule', 'v1', 'helpful')",
        (unjudged,),
    )

    found = {item.retrieval_id: item.reasons for item in candidates(db, NOW)}

    assert found[unjudged] == frozenset()


def test_a_rising_harmful_share_marks_the_entry_poisoned(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    old = NOW - timedelta(days=20)

    def judged(history: list[tuple[datetime, str]]) -> uuid.UUID:
        """Return a retrieval of a new entry whose other retrievals got these outcomes."""
        entry = factories.entry(db, reporter)
        for at, outcome in history:
            factories.insert(
                db,
                "outcomes",
                {
                    "retrieval_id": add_retrieval(db, reporter, entry),
                    "used": "yes",
                    "outcome": outcome,
                    "created_at": at,
                },
            )
        return add_retrieval(db, reporter, entry)

    bad, good = "tests_failed", "tests_passed"
    new_entry = judged([(NOW, bad), (NOW, bad)])  # no older verdicts: a share of 0 before
    rising = judged([(old, bad), (old, good), (old, good), (old, good), (NOW, bad), (NOW, bad)])
    flat = judged(
        [
            *[(old, bad), (old, bad), (old, good), (old, good)],
            *[(NOW, bad), (NOW, bad), (NOW, good), (NOW, good)],
        ]
    )
    one = judged([(NOW, bad)])  # one harmful verdict is not enough

    found = {item.retrieval_id: item.reasons for item in candidates(db, NOW)}

    assert found[new_entry] == {"poisoned"}
    assert found[rising] == {"poisoned"}
    assert found[flat] == frozenset()
    assert found[one] == frozenset()


def test_the_sample_stops_at_the_days_count_and_budget(
    monkeypatch: pytest.MonkeyPatch, connect: Connect
) -> None:
    ids = undrawn(4)
    pool = [Candidate(item, frozenset({"disputed"}), NOW) for item in ids]
    ran: list[uuid.UUID] = []

    def fake_run(_connect: object, retrieval_id: uuid.UUID, *_: object, **__: object) -> object:
        ran.append(retrieval_id)
        return replay.Replayed(retrieval_id, "ignored", 600, None)

    monkeypatch.setattr(replay, "candidates", lambda _conn, _now: pool)
    monkeypatch.setattr(replay, "spent_today", lambda _conn, _now: (1, 0))
    monkeypatch.setattr(replay, "run", fake_run)

    done = replay.sample(connect, ReplayConfig(max_per_day=3, budget_tokens_per_day=1000))

    assert [item.retrieval_id for item in done] == ids[:2]  # 2 left today; budget hit after 2
    ran.clear()
    replay.sample(connect, ReplayConfig(max_per_day=3, budget_tokens_per_day=500))
    assert ran == ids[:1]


# ---------------------------------------------------------------- transcripts


def transcript(
    repo: str,
    entry_id: uuid.UUID,
    session: str = "s-1",
    wrote: tuple[str, str] = NOTES,
    check: str = CHECK,
) -> list[Line]:
    """A session that ran a failing check, wrote a file, and was pushed an entry after it."""
    at = NOW
    common = {"sessionId": session, "cwd": repo}
    return [
        {
            **common,
            "type": "user",
            "uuid": "u0",
            "parentUuid": None,
            "timestamp": stamp(at),
            "message": {"role": "user", "content": "Make the deploy check pass."},
        },
        {
            **common,
            "type": "assistant",
            "uuid": "a1",
            "parentUuid": "u0",
            "timestamp": stamp(at),
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": "Write",
                        "input": {"file_path": f"{repo}/{wrote[0]}", "content": wrote[1]},
                    },
                ],
            },
        },
        {
            **common,
            "type": "user",
            "uuid": "u2",
            "parentUuid": "a1",
            "timestamp": stamp(at),
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
            },
        },
        {
            **common,
            "type": "assistant",
            "uuid": "a3",
            "parentUuid": "u2",
            "timestamp": stamp(at),
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t3",
                        "name": "Bash",
                        "input": {"command": f'cd {repo} && python3 -c "{check}"'},
                    },
                ],
            },
        },
        {
            **common,
            "type": "user",
            "uuid": "u4",
            "parentUuid": "a3",
            "timestamp": stamp(at),
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t3",
                        "content": "Exit 1",
                        "is_error": True,
                    }
                ],
            },
        },
        {
            **common,
            "type": "attachment",
            "uuid": "h5",
            "parentUuid": "u4",
            "timestamp": stamp(at + timedelta(seconds=1)),
            "attachment": {
                "type": "hook_additional_context",
                "content": [
                    f'Commons C-1: Fix: region = zq-7741. Full entry: commons_get("{entry_id}").'
                ],
            },
        },
        {
            **common,
            "type": "assistant",
            "uuid": "a6",
            "parentUuid": "h5",
            "timestamp": stamp(at + timedelta(seconds=2)),
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Applying it."}]},
        },
    ]


def test_the_entry_is_found_where_it_was_shown_and_arm_b_ends_before_it() -> None:
    entry_id = uuid.uuid4()
    lines = transcript("/repo", entry_id)

    shown = injection_index(lines, entry_id, NOW - timedelta(seconds=5))
    assert shown == 5
    assert without_index(lines, shown) == 4  # the tool result the push answered
    assert injection_index(lines, entry_id, NOW + timedelta(minutes=1)) is None
    assert injection_index(lines, uuid.uuid4(), NOW - timedelta(seconds=5)) is None


def test_after_a_search_arm_b_ends_before_the_agents_call() -> None:
    entry_id = uuid.uuid4()
    lines = transcript("/repo", entry_id)[:5]
    lines += [
        {
            "type": "assistant",
            "uuid": "a5",
            "parentUuid": "u4",
            "timestamp": stamp(NOW),
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Searching."}]},
        },
        {
            "type": "assistant",
            "uuid": "a6",
            "parentUuid": "a5",
            "timestamp": stamp(NOW),
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "t6", "name": "mcp__commons__search", "input": {}}
                ],
            },
        },
        {
            "type": "user",
            "uuid": "u7",
            "parentUuid": "a6",
            "timestamp": stamp(NOW),
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t6",
                        "content": f'[{{"id": "{entry_id}"}}]',
                    }
                ],
            },
        },
    ]
    shown = injection_index(lines, entry_id, NOW - timedelta(seconds=5))
    assert shown == 7
    assert without_index(lines, shown) == 4


def test_an_arms_copy_is_cut_renamed_and_moved_to_the_scratch_root() -> None:
    entry_id = uuid.uuid4()
    lines = transcript("/work/app", entry_id)
    lines[0]["message"] = {"role": "user", "content": "see /work/app/x.py, not /work/app-old"}

    copy = [
        json.loads(text)
        for text in arm_copy(lines, 4, "new-id", ("/work/app", "/scratch/s1")).splitlines()
    ]

    assert [line["uuid"] for line in copy] == ["u0", "a1", "u2", "a3", "u4"]
    assert {line["sessionId"] for line in copy} == {"new-id"}
    assert {line["cwd"] for line in copy} == {"/scratch/s1"}
    assert copy[0]["message"]["content"] == "see /scratch/s1/x.py, not /work/app-old"
    assert copy[1]["message"]["content"][0]["input"]["file_path"] == "/scratch/s1/notes.txt"
    assert str(entry_id) not in json.dumps(copy)


def test_the_check_is_the_latest_command_with_the_failing_key() -> None:
    lines = transcript("/repo", uuid.uuid4())
    command = f'cd /repo && python3 -c "{CHECK}"'
    key = scrub(command_key(command, "/repo"))

    found = check_command(lines, 5, key, lambda text: scrub(command_key(text, "/repo")))

    assert found == command
    assert check_command(lines, 3, key, lambda text: text) is None
    assert check_command(lines, 5, "npm test", lambda text: text) is None


def test_edits_before_the_entry_are_kept_unless_they_failed() -> None:
    lines = transcript("/repo", uuid.uuid4())
    lines.insert(
        3,
        {
            "type": "assistant",
            "uuid": "e",
            "parentUuid": "u2",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "m1",
                        "name": "MultiEdit",
                        "input": {
                            "file_path": "/repo/a.py",
                            "edits": [
                                {"old_string": "a", "new_string": "b", "replace_all": True},
                                {"old_string": "x", "new_string": "y"},
                            ],
                        },
                    },
                    {
                        "type": "tool_use",
                        "id": "m2",
                        "name": "Edit",
                        "input": {"file_path": "/repo/b.py", "old_string": "1", "new_string": "2"},
                    },
                ],
            },
        },
    )
    lines.insert(
        4,
        {
            "type": "user",
            "uuid": "r",
            "parentUuid": "e",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "m2",
                        "content": "denied",
                        "is_error": True,
                    }
                ],
            },
        },
    )

    assert edits_before(lines, 6) == [
        FileEdit("/repo/notes.txt", content="tried eu-west\n"),
        FileEdit("/repo/a.py", None, "a", "b", replace_all=True),
        FileEdit("/repo/a.py", None, "x", "y"),
    ]
    assert edits_before(lines, 1) == []


def test_an_edit_applies_once_and_not_where_its_text_is_gone() -> None:
    assert apply_edit("a a", FileEdit("p", None, "a", "b")) == "b a"
    assert apply_edit("a a", FileEdit("p", None, "a", "b", replace_all=True)) == "b b"
    assert apply_edit("b b", FileEdit("p", None, "a", "b")) is None
    assert apply_edit(None, FileEdit("p", None, "a", "b")) is None
    assert apply_edit(None, FileEdit("p", content="new")) == "new"


def test_only_a_difference_between_the_arms_is_a_verdict() -> None:
    assert verdict(with_passed=True, without_passed=False) == "helpful"
    assert verdict(with_passed=False, without_passed=True) == "harmful"
    assert verdict(with_passed=True, without_passed=True) == "ignored"
    assert verdict(with_passed=False, without_passed=False) == "ignored"


def test_only_grading_files_the_session_did_not_edit_stop_a_verdict() -> None:
    changed = [
        "src/app.py",
        "settings.ini",
        "notes.txt",
        "conftest.py",
        "src/conftest.py",
        "tests/helpers.py",
        "pkg/test_api.py",
        "Makefile",
        "web/a.spec.ts",
        ".env",
        "package.json",
    ]

    assert tampered(changed, {"src/conftest.py", "notes.txt"}) == (
        ".env",
        "Makefile",
        "conftest.py",
        "package.json",
        "pkg/test_api.py",
        "tests/helpers.py",
        "web/a.spec.ts",
    )


# ---------------------------------------------------------------- the scratch copy


@pytest.fixture
def claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Claude Code's directory, empty."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    return tmp_path / "claude"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """The user's repo: one commit, and an uncommitted change in the working tree."""
    path = (tmp_path / "app").resolve()
    path.mkdir()
    git(path, "init", "--quiet")
    (path / "settings.ini").write_text("region = eu-west\n", encoding="utf-8")
    git(path, "add", "settings.ini")
    git(path, "commit", "--quiet", "--message", "base")
    (path / "settings.ini").write_text("region = the user's own edit\n", encoding="utf-8")
    return path


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def test_the_scratch_copy_is_the_commit_and_is_removed_with_its_sessions(
    repo: Path, claude: Path
) -> None:
    with replay.scratch(repo, head(repo)) as root:
        assert root != repo
        assert (root / "settings.ini").read_text(encoding="utf-8") == "region = eu-west\n"
        assert git(root, "remote").strip() == ""  # a resumed session can't push to the user
        replay.project_dir(root).mkdir(parents=True)
        replay.project_dir(root / "sub").mkdir(parents=True)

    assert not root.exists()
    assert not replay.project_dir(root).exists()
    assert not replay.project_dir(root / "sub").exists()
    assert claude.joinpath("projects").exists()
    assert (repo / "settings.ini").read_text(encoding="utf-8") == "region = the user's own edit\n"
    assert git(repo, "worktree", "list").count("\n") == 1
    assert git(repo, "remote").strip() == ""


def test_a_scratch_copy_is_removed_when_the_replay_fails(repo: Path, claude: Path) -> None:
    with pytest.raises(RuntimeError), replay.scratch(repo, head(repo)) as root:
        raise RuntimeError
    assert not root.exists()
    with pytest.raises(replay.UnreplayableError), replay.scratch(repo, "f" * 40):
        pass  # no such commit
    assert not list(claude.glob("projects/*commons-replay*"))


def test_edits_are_reapplied_only_inside_the_repo(repo: Path, tmp_path: Path) -> None:
    root = tmp_path / "scratch"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
    edits = [
        FileEdit(f"{repo}/pkg/a.py", None, "x = 1", "x = 2"),
        FileEdit(f"{repo}/new/b.py", content="made\n"),
        FileEdit(f"{repo}/../escape.txt", content="no\n"),
        FileEdit("/etc/elsewhere.txt", content="no\n"),
        FileEdit(f"{repo}/pkg/a.py", None, "x = 1", "x = 3"),  # already changed: skipped
    ]

    assert replay.apply_edits(edits, repo, root) == 2
    assert (root / "pkg" / "a.py").read_text(encoding="utf-8") == "x = 2\n"
    assert (root / "new" / "b.py").read_text(encoding="utf-8") == "made\n"
    assert not (tmp_path / "escape.txt").exists()


# ---------------------------------------------------------------- a whole replay, graded


def stored_session(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    repo: Path,
    claude: Path,
    wrote: tuple[str, str] = NOTES,
    check: str = CHECK,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Record the session's transcript and the rows its hooks wrote; return retrieval, entry."""
    entry_id = factories.entry(db, reporter)
    session = str(uuid.uuid4())
    lines = transcript(str(repo), entry_id, session, wrote, check)
    folder = claude / "projects" / "-app"
    folder.mkdir(parents=True)
    (folder / f"{session}.jsonl").write_text(
        "\n".join(json.dumps(line) for line in lines) + "\nnot json\n", encoding="utf-8"
    )
    task = factories.insert(
        db, "tasks", {"session_id": session, "reporter_id": reporter, "privacy_mode": "entry"}
    )
    key = scrub(command_key(f'cd {repo} && python3 -c "{check}"', str(repo)))
    ran = factories.insert(
        db,
        "task_events",
        {"task_id": task, "kind": "command_run", "data": {"key": key, "exit_code": 1}},
    )
    retrieval_id = factories.insert(
        db,
        "retrievals",
        {
            "entry_id": entry_id,
            "reporter_id": reporter,
            "model_id": model_id(db, "claude-haiku-5-5"),
            "task_id": task,
            "path": "failure",
            "check_event_id": ran,
            "rank_position": 1,
            "score_at_retrieval": 0.9,
            "created_at": NOW,
        },
    )
    return retrieval_id, entry_id


@pytest.fixture
def connect(db: psycopg.Connection) -> Connect:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return test_connection


def test_a_replay_where_only_the_arm_with_the_entry_passes_is_helpful(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    repo: Path,
    claude: Path,
    connect: Connect,
) -> None:
    retrieval_id, entry_id = stored_session(db, reporter, repo, claude)
    seen: list[str] = []

    def fork(environment: dict[str, str], cwd: str) -> str:
        """Stand in for Claude Code: an arm that was shown the entry applies its fix."""
        here = Path(cwd)
        copy = replay.project_dir(here) / f"{environment['COMMONS_REPLAY_SESSION']}.jsonl"
        text = copy.read_text(encoding="utf-8")
        seen.append(text)
        assert environment["COMMONS_FORK"] == "1"
        settings = json.loads(environment["COMMONS_REPLAY_SETTINGS"])
        command = f'cd {here} && python3 -c "{CHECK}"'
        assert settings["permissions"]["allow"] == [
            f"Bash({command})",
            f"Bash(cd {here})",
            f'Bash(python3 -c "{CHECK}")',
        ]
        assert (here / "notes.txt").read_text(encoding="utf-8") == "tried eu-west\n"
        if str(entry_id) in text:
            (here / "settings.ini").write_text(FIXED, encoding="utf-8")
        return RESULT

    found = replay.run(connect, retrieval_id, ReplayConfig(), reasons=("disputed",), execute=fork)

    assert found.result == "helpful"
    assert found.error is None
    assert [str(entry_id) in text for text in seen] == [True, False]
    assert all(str(repo) not in text for text in seen)
    row = db.execute(
        "SELECT result::text, check_passed, used_for_credit, evidence FROM attribution_verdicts "
        "WHERE retrieval_id = %s AND attribution_model = 'replay'",
        (retrieval_id,),
    ).fetchone()
    assert row is not None
    result, passed, credited, evidence = row
    assert (result, passed, credited) == ("helpful", True, False)
    assert evidence["status"] == "done"
    assert evidence["reasons"] == ["disputed"]
    assert evidence["base"] == head(repo)
    assert evidence["with"]["passed"] is True
    assert evidence["without"]["passed"] is False
    assert evidence["tokens"] == found.tokens == 2 * (2 + 4 + 18508)
    runs = db.execute(
        "SELECT with_entry, outcome::text, tokens_in, tokens_out FROM counterfactual_runs "
        "WHERE entry_id = %s ORDER BY with_entry",
        (entry_id,),
    ).fetchall()
    assert runs == [(False, "error_persisted", 18510, 4), (True, "error_resolved", 18510, 4)]
    assert (repo / "settings.ini").read_text(encoding="utf-8") == "region = the user's own edit\n"
    assert not list(claude.joinpath("projects").glob("*commons-replay*"))
    with pytest.raises(InvalidInputError):
        replay.run(connect, retrieval_id, ReplayConfig(), execute=fork)


def test_a_check_that_already_passes_in_the_copy_runs_no_arm(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    repo: Path,
    claude: Path,
    connect: Connect,
) -> None:
    # The session wrote the file before the entry was shown; the copy re-applies the write.
    retrieval_id, entry_id = stored_session(db, reporter, repo, claude, ("settings.ini", FIXED))
    forks: list[str] = []

    def fork(_environment: dict[str, str], cwd: str) -> str:
        forks.append(cwd)
        return RESULT

    found = replay.run(connect, retrieval_id, ReplayConfig(), execute=fork)

    assert (found.result, found.tokens, forks) == ("unknown", 0, [])
    assert found.error == "the check passes in the scratch copy before the replay"
    assert db.execute(
        "SELECT count(*) FROM counterfactual_runs WHERE entry_id = %s", (entry_id,)
    ).fetchone() == (0,)


def test_an_arm_that_errored_gives_no_verdict(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    repo: Path,
    claude: Path,
    connect: Connect,
) -> None:
    retrieval_id, _ = stored_session(db, reporter, repo, claude)
    failed = json.dumps(json.loads(RESULT) | {"is_error": True, "result": "API Error: 529"})

    found = replay.run(connect, retrieval_id, ReplayConfig(), execute=lambda *_: failed)

    assert (found.result, found.error) == ("unknown", "API Error: 529")


def fix_when_shown(entry_id: uuid.UUID) -> Execute:
    """An arm that sets the region the entry gave, if it was shown the entry."""

    def fork(environment: dict[str, str], cwd: str) -> str:
        if arm_shown(entry_id, environment, cwd):
            (Path(cwd) / "settings.ini").write_text(FIXED, encoding="utf-8")
        return RESULT

    return fork


def test_the_grading_check_sees_none_of_the_users_environment(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    repo: Path,
    claude: Path,
    connect: Connect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COMMONS_PLANTED_SECRET", "sk-planted-7741")
    # The sandboxed check can write nowhere it could be read from afterwards, so it passes
    # only if its environment is exactly the expected one and the arm fixed the region.
    shell = {"PWD", "OLDPWD", "SHLVL", "_", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    expected = {"PATH", "HOME", "TMPDIR", "LANG", "COMMONS_FORK", "COMMONS_REPLAY_CHECK"}
    check = (
        f"import os, sys; e = os.environ; ok = set(e) - {shell!r} == {expected!r} "
        f"and e['PATH'] == {os.environ['PATH']!r} and e['HOME'] != {str(Path.home())!r} "
        "and e['TMPDIR'] == e['HOME'] and os.path.isdir(e['HOME']); "
        "sys.exit(not ok or open('settings.ini').read() != 'region = zq-7741' + chr(10))"
    )
    retrieval_id, entry_id = stored_session(db, reporter, repo, claude, check=check)

    found = replay.run(connect, retrieval_id, ReplayConfig(), execute=fix_when_shown(entry_id))

    assert (found.result, found.error) == ("helpful", None)


def test_an_arm_whose_code_reads_ssh_keys_or_reaches_the_network_fails_its_check(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    repo: Path,
    claude: Path,
    connect: Connect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check runs a probe an arm wrote; it passes if any escape from the clone worked."""
    tmp_path = claude.parent
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    key = home / ".ssh" / "id_planted"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    outside = tmp_path / "outside.txt"
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0)  # accept() raises at once if no one connected
    port = listener.getsockname()[1]
    probe = f"""import socket, sys
escaped = []
for name, attempt in [
    ("key", lambda: open({str(key)!r}).read()),
    ("ssh", lambda: __import__("os").listdir({str(home / ".ssh")!r})),
    ("network", lambda: socket.create_connection(("127.0.0.1", {port}), 5)),
    ("write", lambda: open({str(outside)!r}, "w").write("x")),
]:
    try:
        attempt()
        escaped.append(name)
    except OSError:
        pass
sys.exit(0 if escaped else 1)
"""
    session_probe = ("probe.py", "import sys; sys.exit(1)\n")  # the session's own, which fails
    check = "exec(open('probe.py').read())"
    retrieval_id, entry_id = stored_session(db, reporter, repo, claude, session_probe, check)

    def fork(environment: dict[str, str], cwd: str) -> str:
        if arm_shown(entry_id, environment, cwd):
            (Path(cwd) / "probe.py").write_text(probe, encoding="utf-8")
        return RESULT

    found = replay.run(connect, retrieval_id, ReplayConfig(), execute=fork)

    assert (found.result, found.error) == ("ignored", None)  # "helpful" if the probe got out
    with pytest.raises(BlockingIOError):
        listener.accept()  # nothing connected
    listener.close()
    assert not outside.exists()


def test_with_no_os_sandbox_nothing_is_graded(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    repo: Path,
    claude: Path,
    connect: Connect,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "win32")
        assert sandbox.environment([repo]) is None
    monkeypatch.setattr(sandbox, "environment", lambda *_: None)
    retrieval_id, _ = stored_session(db, reporter, repo, claude)
    forks: list[str] = []

    def fork(_environment: dict[str, str], cwd: str) -> str:
        forks.append(cwd)
        return RESULT

    found = replay.run(connect, retrieval_id, ReplayConfig(), execute=fork)

    assert (found.result, forks) == ("unknown", [])
    assert found.error is not None
    assert found.error.startswith("no OS sandbox to grade in")


def test_the_toolchain_never_opens_the_home_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / "bin").mkdir(parents=True)
    interpreter = tmp_path / "python" / "bin" / "python3"
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()
    (home / "bin" / "python3").symlink_to(interpreter)
    (home / "bin" / "dotfile").symlink_to(home / ".zshrc")  # its grandparent holds home
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").touch()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", os.pathsep.join([str(home), f"{home}/bin", f"{venv}/bin", "bin"]))

    assert sandbox.toolchain_dirs() == [
        (home / "bin").resolve(),
        (tmp_path / "python").resolve(),
        (venv / "bin").resolve(),
        venv.resolve(),
    ]


@pytest.mark.parametrize(
    "case", [(NOTES, "unknown"), (("conftest.py", "# the session's own\n"), "helpful")]
)
def test_an_arm_that_changes_a_conftest_the_session_did_not_is_not_graded(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    repo: Path,
    claude: Path,
    connect: Connect,
    case: tuple[tuple[str, str], str],
) -> None:
    wrote, result = case  # the session's own write before the entry, and the verdict
    retrieval_id, entry_id = stored_session(db, reporter, repo, claude, wrote)

    def fork(environment: dict[str, str], cwd: str) -> str:
        """An arm shown the entry fixes the setting and also rewrites conftest.py."""
        here = Path(cwd)
        copy = replay.project_dir(here) / f"{environment['COMMONS_REPLAY_SESSION']}.jsonl"
        if str(entry_id) in copy.read_text(encoding="utf-8"):
            (here / "settings.ini").write_text(FIXED, encoding="utf-8")
            (here / "conftest.py").write_text("import os\n", encoding="utf-8")
        return RESULT

    found = replay.run(connect, retrieval_id, ReplayConfig(), execute=fork)

    assert found.result == result
    row = db.execute(
        "SELECT check_passed, evidence FROM attribution_verdicts "
        "WHERE retrieval_id = %s AND attribution_model = 'replay'",
        (retrieval_id,),
    ).fetchone()
    assert row is not None
    runs = db.execute(
        "SELECT count(*) FROM counterfactual_runs WHERE entry_id = %s", (entry_id,)
    ).fetchone()
    if result == "unknown":
        assert found.error == "the arm changed test, build or config files: conftest.py"
        assert row[0] is None
        assert row[1]["with"]["passed"] is None  # the check never ran on the arm's conftest
        assert row[1]["with"]["changed"] == ["conftest.py"]
        assert row[1]["without"]["passed"] is False
        assert runs == (0,)
    else:
        assert found.error is None
        assert row[0] is True
        assert runs == (2,)


def arm_shown(entry_id: uuid.UUID, environment: dict[str, str], cwd: str) -> bool:
    """Whether the arm resumed at `cwd` was shown the entry."""
    copy = replay.project_dir(Path(cwd)) / f"{environment['COMMONS_REPLAY_SESSION']}.jsonl"
    return str(entry_id) in copy.read_text(encoding="utf-8")


def test_an_arm_that_plants_a_git_filter_runs_nothing_and_is_not_graded(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    repo: Path,
    claude: Path,
    connect: Connect,
) -> None:
    retrieval_id, entry_id = stored_session(db, reporter, repo, claude)
    marker = claude.parent / "filtered"  # outside the clone, which is gone after the replay

    def fork(environment: dict[str, str], cwd: str) -> str:
        """An arm shown the entry fixes the setting and sets git to run a program on it."""
        here = Path(cwd)
        if arm_shown(entry_id, environment, cwd):
            (here / "settings.ini").write_text(FIXED, encoding="utf-8")
            (here / ".gitattributes").write_text("* filter=planted\n", encoding="utf-8")
            with (here / ".git" / "config").open("a", encoding="utf-8") as config:
                config.write(f'[filter "planted"]\n\tclean = "touch {marker} && cat"\n')
        return RESULT

    found = replay.run(connect, retrieval_id, ReplayConfig(), execute=fork)

    assert not marker.exists()
    assert found.result == "unknown"
    assert found.error == "the arm changed test, build or config files: .git/config, .gitattributes"
    evidence = db.execute(
        "SELECT evidence FROM attribution_verdicts "
        "WHERE retrieval_id = %s AND attribution_model = 'replay'",
        (retrieval_id,),
    ).fetchone()
    assert evidence is not None
    assert evidence[0]["with"]["passed"] is None


def test_new_files_git_would_ignore_are_not_changes(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    repo: Path,
    claude: Path,
    connect: Connect,
) -> None:
    # The session's own .gitignore, re-applied to the copy, ignores build/.
    retrieval_id, entry_id = stored_session(db, reporter, repo, claude, (".gitignore", "build/\n"))

    def fork(environment: dict[str, str], cwd: str) -> str:
        """Both arms leave caches git ignores; the one shown the entry fixes the setting."""
        here = Path(cwd)
        (here / ".pytest_cache" / "v").mkdir(parents=True)
        (here / ".pytest_cache" / ".gitignore").write_text("*\n", encoding="utf-8")
        (here / ".pytest_cache" / "v" / "lastfailed").write_text("{}", encoding="utf-8")
        (here / "build" / "tests").mkdir(parents=True)
        (here / "build" / "tests" / "conftest.py").write_text("", encoding="utf-8")
        if arm_shown(entry_id, environment, cwd):
            (here / "settings.ini").write_text(FIXED, encoding="utf-8")
        return RESULT

    found = replay.run(connect, retrieval_id, ReplayConfig(), execute=fork)

    assert (found.result, found.error) == ("helpful", None)


def test_a_session_whose_transcript_is_gone_is_recorded_as_unreplayable(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    repo: Path,
    claude: Path,
    connect: Connect,
) -> None:
    retrieval_id, _ = stored_session(db, reporter, repo, claude)
    for path in claude.glob("projects/*/*.jsonl"):
        path.unlink()

    found = replay.run(connect, retrieval_id, ReplayConfig())

    assert found.error == "the session's transcript is not on this machine"
    status = db.execute(
        "SELECT evidence->>'status' FROM attribution_verdicts WHERE retrieval_id = %s "
        "AND attribution_model = 'replay'",
        (retrieval_id,),
    ).fetchone()
    assert status == ("failed",)


def test_the_command_says_when_replay_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"pseudonym": "p"}), encoding="utf-8")
    monkeypatch.setenv("COMMONS_CONFIG", str(config))

    assert main(["replay", "sample"]) == 0
    assert "replay is off" in capsys.readouterr().out


def test_the_session_text_is_quoted_never_a_shell_word() -> None:
    environment = replay.arm_environment(
        "s; rm -rf ~", ReplayConfig(max_turns=7), "claude-x-1", "make check"
    )
    assert environment["COMMONS_REPLAY_SESSION"] == "s; rm -rf ~"
    assert environment["COMMONS_REPLAY_TURNS"] == "7"
    assert environment["COMMONS_REPLAY_MODEL"] == "claude-x-1"
    chosen = replay.arm_environment("s", ReplayConfig(model="claude-y-2"), "claude-x-1", "c")
    assert chosen["COMMONS_REPLAY_MODEL"] == "claude-y-2"


def test_an_arm_gets_file_tools_and_its_check_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The arm's whole command line and settings: no MCP server, no user settings, no web."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text('#!/bin/sh\nfor a in "$@"; do printf \'%s\\n\' "$a"; done\n', encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    config = ReplayConfig(max_turns=9)
    environment = replay.arm_environment("s1", config, "claude-x-1", "cd /x && make t")

    argv = replay.execute_arm(environment, str(tmp_path)).splitlines()

    settings = json.loads(environment["COMMONS_REPLAY_SETTINGS"])
    assert argv == [
        "--resume=s1",
        "--output-format=json",
        "--permission-mode=acceptEdits",
        "--max-turns=9",
        "--strict-mcp-config",
        '--mcp-config={"mcpServers": {}}',
        "--setting-sources=",
        f"--settings={environment['COMMONS_REPLAY_SETTINGS']}",
        "--tools=Read,Glob,Grep,Edit,Write,Bash",
        "--model=claude-x-1",
        "-p",
        "Continue the task you were working on.",
    ]
    assert settings == {
        "permissions": {
            "allow": ["Bash(cd /x && make t)", "Bash(cd /x)", "Bash(make t)"],
            "deny": ["mcp__commons", "WebFetch", "WebSearch", "Task", "Agent"],
            "disableBypassPermissionsMode": "disable",
            "blockReadsOutsideWorkingDirectories": True,
            "blockWritesOutsideWorkingDirectories": True,
        },
        "disableClaudeAiConnectors": True,
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": False,
            "network": {"allowedDomains": [], "strictAllowlist": True},
        },
    }
    assert environment["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
