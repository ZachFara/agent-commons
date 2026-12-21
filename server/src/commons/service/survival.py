"""Attribution model H on this machine (decision 2026-12-20-MIT-960-survival).

At Stop, `remember` keeps a local record per used fix: the repo, its default branch and tip,
the session's commits and hashes of the fix's changed lines. No code text, and nothing leaves
the machine. `check`, run by SessionStart at most once a day, reads the default branch for
records at least `survival_days` old and sends only the verdict.

Git runs with a literal argv; repo, refs and SHAs travel by `cwd` and stdin.
"""

import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from commons.domain.survival import (
    SHA,
    Followed,
    SurvivalVerdict,
    judge,
    parse_log,
)
from commons.service.identity import read_config
from commons.service.local_state import state_dir

logger = logging.getLogger("commons.hooks")

SURVIVAL_DAYS = 14  # the config's `survival_days` overrides it
CHECK_EVERY = 86400  # seconds
GIT_TIMEOUT = 30  # seconds per git command
CHECK_BUDGET = 10.0  # seconds for the daily check, well under SessionStart's 30s hook timeout
CLOCK_SKEW = timedelta(seconds=5)
_REF = re.compile(r"refs/[A-Za-z0-9._/-]+")
Send = Callable[[str, UUID, SurvivalVerdict], None]
# Config a hostile repo could use to run a program, overridden for every git command. The
# empty safe.directory resets a user's `safe.directory=*`, so git refuses a repo another
# user owns even then. No transport may run either: a partial clone fetches missing objects
# from its promisor remote, through the repo's own uploadpack, sshCommand or ext:: URL.
# `protocol.allow` is only the default, so each protocol's own key is overridden too.
_HARDENED = {
    "core.fsmonitor": "false",
    "blame.ignoreRevsFile": "",  # a missing file makes blame fail, and failing is a fallback
    "diff.external": "",
    "core.hooksPath": "/dev/null",
    "log.showSignature": "false",
    "safe.directory": "",
    "protocol.allow": "never",
    "protocol.file.allow": "never",
    "protocol.ext.allow": "never",
    "protocol.ssh.allow": "never",
    "protocol.git.allow": "never",
    "protocol.http.allow": "never",
    "protocol.https.allow": "never",
    "core.sshCommand": "false",
}


@dataclass(frozen=True)
class _Record:
    session_id: str
    repo: str  # the git common dir, so a removed worktree can still be checked
    ref: str
    base: str  # the default branch's tip at the first Stop
    recorded_at: datetime
    followed: Followed


def survival_days() -> int:
    """Days to wait before judging: the config's `survival_days`, else 14."""
    days = read_config().get("survival_days", SURVIVAL_DAYS)
    return days if isinstance(days, int) and days >= 0 else SURVIVAL_DAYS


def remember(
    session_id: str, cwd: str | None, fixes: dict[UUID, tuple[datetime, frozenset[str]]]
) -> None:
    """Record each used fix's work: retrieval id to (retrieved at, changed-line hashes).

    Nothing is recorded outside a git repo or without a default branch (origin's HEAD, else
    main, else master). Later Stops add commits and lines; the first Stop's tip stays the base.
    """
    if not fixes or cwd is None or not Path(cwd).is_dir():
        return
    repo = Path(cwd)
    common, default = common_dir(repo), _default_branch(repo)
    if common is None or default is None:
        return
    ref, tip = default
    head = _head_commits(repo)
    on_default = _default_commits(repo, tip)
    for retrieval_id, (retrieved_at, hunks) in fixes.items():
        old = _read(_path(retrieval_id))
        earlier = old.followed if old else Followed(frozenset(), frozenset(), frozenset())
        commits = earlier.commits | {sha for sha, at in head if at >= retrieved_at - CLOCK_SKEW}
        lines = earlier.hunks | hunks
        if not commits and not lines:
            continue
        _write(
            _path(retrieval_id),
            _Record(
                session_id=session_id,
                repo=str(common),
                ref=old.ref if old else ref,
                base=old.base if old else tip,
                recorded_at=old.recorded_at if old else datetime.now(UTC),
                followed=Followed(commits, earlier.on_default | (commits & on_default), lines),
            ),
        )


def check_daily(send: Send) -> None:
    """Run `check` unless it ran in the last day."""
    marker = state_dir() / "survival-checked"
    if marker.exists() and time.time() - marker.stat().st_mtime < CHECK_EVERY:
        return
    marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker.touch()
    check(send, budget=CHECK_BUDGET)


def check(
    send: Send, now: datetime | None = None, budget: float | None = None
) -> list[SurvivalVerdict]:
    """Judge and send every record old enough; return the verdicts sent.

    A record whose repo or base commit is gone is dropped unjudged. One whose verdict can't be
    sent, or whose git log timed out, stays for the next check. With a `budget` (seconds) the
    check stops when it runs out and leaves the rest; least recently tried records go first.
    """
    now = now or datetime.now(UTC)
    wait = timedelta(days=survival_days())
    deadline = None if budget is None else time.monotonic() + budget
    sent = []
    paths = (state_dir() / "survival").glob("*.json")
    for path in sorted(paths, key=lambda path: path.stat().st_mtime):
        timeout = GIT_TIMEOUT if deadline is None else min(GIT_TIMEOUT, deadline - time.monotonic())
        if timeout <= 0:
            break
        record = _read(path)
        if record is not None and now - record.recorded_at < wait:
            continue
        try:
            log = None if record is None else _default_log(record, timeout)
        except subprocess.TimeoutExpired:
            logger.warning("survival check of %s timed out; kept for the next check", path.stem)
            path.touch()  # to the back of the queue, so it can't starve the others
            continue
        if record is None or log is None:
            path.unlink()
            continue
        verdict = judge(record.followed, parse_log(log), record.recorded_at, now)
        try:
            send(record.session_id, UUID(path.stem), verdict)
        except Exception:
            logger.exception("survival verdict for %s not sent", path.stem)
            continue
        path.unlink()
        sent.append(verdict)
    return sent


def _path(retrieval_id: UUID) -> Path:
    return state_dir() / "survival" / f"{retrieval_id}.json"


def _write(path: Path, record: _Record) -> None:
    data = {
        "session_id": record.session_id,
        "repo": record.repo,
        "ref": record.ref,
        "base": record.base,
        "recorded_at": record.recorded_at.isoformat(),
        "commits": sorted(record.followed.commits),
        "on_default": sorted(record.followed.on_default),
        "hunks": sorted(record.followed.hunks),
    }
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(data, file)


def _read(path: Path) -> _Record | None:
    """Return the record, or None if it is missing or not one we wrote."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        record = _Record(
            session_id=str(data["session_id"]),
            repo=str(data["repo"]),
            ref=str(data["ref"]),
            base=str(data["base"]),
            recorded_at=datetime.fromisoformat(data["recorded_at"]),
            followed=Followed(
                frozenset(data["commits"]), frozenset(data["on_default"]), frozenset(data["hunks"])
            ),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None
    ok = _REF.fullmatch(record.ref) and SHA.fullmatch(record.base)
    return record if ok else None


def run_git(
    repo: Path | str,
    run: Callable[[dict[str, str]], "subprocess.CompletedProcess[str]"],
    *,
    raise_timeout: bool = False,
    timeout: float = GIT_TIMEOUT,
) -> str | None:
    """Run one git command in `repo`; its stdout, or None if it failed or can't run safely.

    A repo another user owns, or a partial clone, is skipped. The environment drops GIT_*
    variables (inside a git hook they point at another repo), reads no system config, fetches
    no missing objects and sets `_HARDENED`. The partial-clone probe gets at most `timeout`.
    """
    if not _owned(repo):
        return None
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env |= {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_CONFIG_COUNT": str(len(_HARDENED)),
    }
    for index, (key, value) in enumerate(_HARDENED.items()):
        env |= {f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value}
    try:
        done = None if _partial_clone(repo, env, timeout) else run(env)
    except subprocess.TimeoutExpired:
        if raise_timeout:
            raise
        return None
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done and done.returncode == 0 else None


def _owned(repo: Path | str) -> bool:
    try:
        return Path(repo).stat().st_uid == os.getuid()
    except OSError:
        return False


def _partial_clone(repo: Path | str, env: dict[str, str], timeout: float) -> bool:
    """Say a repo is a partial clone unless git reads its config and finds no promisor."""
    done = subprocess.run(
        [
            "/usr/bin/env",
            "git",
            "config",
            "--get-regexp",
            r"^(extensions\.partialclone|remote\..*\.promisor)$",
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=min(GIT_TIMEOUT, timeout),
    )
    return done.returncode != 1  # 1: no such key; 0: found one; anything else: unreadable


def common_dir(repo: Path) -> Path | None:
    """Return the repo's git common dir (shared by its worktrees); None if git can't say."""
    out = run_git(
        repo,
        lambda env: subprocess.run(
            ["/usr/bin/env", "git", "rev-parse", "--git-common-dir"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_TIMEOUT,
        ),
    )
    return None if not out else (repo / out.strip()).resolve()


def _default_branch(repo: Path) -> tuple[str, str] | None:
    """Return the default branch's ref and tip: origin's HEAD, else main, else master."""
    out = run_git(
        repo,
        lambda env: subprocess.run(
            [
                "/usr/bin/env",
                "git",
                "for-each-ref",
                "--format=%(refname)%09%(symref)%09%(objectname)",
                "refs/remotes/origin/HEAD",
                "refs/heads/main",
                "refs/heads/master",
            ],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_TIMEOUT,
        ),
    )
    found = {}
    for line in (out or "").splitlines():
        name, target, tip = line.split("\t")
        found[name] = (target or name, tip)
    for name in ("refs/remotes/origin/HEAD", "refs/heads/main", "refs/heads/master"):
        if name in found and _REF.fullmatch(found[name][0]) and SHA.fullmatch(found[name][1]):
            return found[name]
    return None


def _head_commits(repo: Path) -> list[tuple[str, datetime]]:
    out = run_git(
        repo,
        lambda env: subprocess.run(
            ["/usr/bin/env", "git", "log", "--format=%H %ct", "--max-count=200", "HEAD"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_TIMEOUT,
        ),
    )
    pairs = (line.split(" ") for line in (out or "").splitlines())
    return [(sha, datetime.fromtimestamp(int(at), UTC)) for sha, at in pairs]


def _default_commits(repo: Path, tip: str) -> frozenset[str]:
    """Return the default branch's 200 most recent commits, as far back as HEAD's are read."""
    out = run_git(
        repo,
        lambda env: subprocess.run(
            ["/usr/bin/env", "git", "log", "--stdin", "--format=%H", "--max-count=200"],
            input=f"{tip}\n",
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_TIMEOUT,
        ),
    )
    return frozenset((out or "").split())


def _default_log(record: _Record, timeout: float) -> str | None:
    """Return the default branch's commits after the base, oldest first, with their patches.

    None if the repo or base is gone; raises `subprocess.TimeoutExpired` if git runs too long.
    """
    if not Path(record.repo).is_dir():
        return None
    return run_git(
        record.repo,
        lambda env: subprocess.run(
            [
                "/usr/bin/env",
                "git",
                "log",
                "--stdin",
                "--reverse",
                "--format=%x1e%H%x1f%ct%x1f%B%x1f",
                "--patch",
                "--unified=0",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
            ],
            input=f"{record.base}..{record.ref}\n",
            cwd=record.repo,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        ),
        raise_timeout=True,
        timeout=timeout,
    )
