"""Attribution model H, survival (decision 2026-12-20-MIT-960-survival).

Did the work a used fix showed up in land on the repo's default branch, and stay there? The
hook client follows the fix by commit SHAs and by hashes of the changed lines that carry the
fix's artifacts, never by code text, so a squash merge (new SHA, same lines) still counts.
"""

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from commons.domain.outcomes import VerdictResult
from commons.domain.usage import ArtifactFrequencies, fix_artifacts

SURVIVAL_VERSION = "survival-v1"
SHA = re.compile(r"[0-9a-f]{40}")
_REVERTS = re.compile(r"This reverts commit ([0-9a-f]{40})")


def line_hash(line: str) -> str:
    """Hash one changed line, ignoring indentation and trailing space."""
    return hashlib.sha256(line.strip().encode("utf-8")).hexdigest()


def fix_lines(fix: str, texts: Iterable[str], frequencies: ArtifactFrequencies) -> frozenset[str]:
    """Hash each written line that holds one of the fix's weighted artifacts."""
    artifacts = {a for a in fix_artifacts(fix) if frequencies.weight(a) > 0}
    return frozenset(
        line_hash(line)
        for text in texts
        for line in text.splitlines()
        if line.strip() and any(a in line.lower() for a in artifacts)
    )


@dataclass(frozen=True)
class Commit:
    """One commit on the default branch: what it reverts by message, and lines it changed."""

    sha: str
    at: datetime
    reverts: frozenset[str]
    added: frozenset[str]
    removed: frozenset[str]


def parse_log(text: str) -> list[Commit]:
    """Read `git log --patch --unified=0 --format=%x1e%H%x1f%ct%x1f%B%x1f` output.

    Each commit opens with a record separator, then its SHA, commit time and message split by
    unit separators; its patch follows the last one.
    """
    commits = []
    for chunk in text.split("\x1e")[1:]:
        sha, at, message, patch = chunk.split("\x1f", 3)
        lines = patch.splitlines()
        commits.append(
            Commit(
                sha=sha,
                at=datetime.fromtimestamp(int(at), UTC),
                reverts=frozenset(_REVERTS.findall(message)),
                added=_changed(lines, "+"),
                removed=_changed(lines, "-"),
            )
        )
    return commits


def _changed(lines: list[str], sign: str) -> frozenset[str]:
    header = sign * 3 + " "  # `+++ b/path` and `--- a/path` name files
    return frozenset(
        line_hash(line[1:])
        for line in lines
        if line.startswith(sign) and not line.startswith(header) and line[1:].strip()
    )


@dataclass(frozen=True)
class SurvivalVerdict:
    """What the hook client sends: only these three values leave the machine."""

    landed: bool
    reverted: bool
    survived_days: int | None  # from the session to the revert, or to the check; None unlanded

    def result(self) -> VerdictResult:
        """Reverted is harmful, landed and kept is helpful; never landed says nothing."""
        if self.reverted:
            return "harmful"
        return "helpful" if self.landed else "unknown"


@dataclass(frozen=True)
class Followed:
    """What the Stop hook recorded about a used fix's work in one repo."""

    commits: frozenset[str]  # made in the session window
    on_default: frozenset[str]  # of those, already on the default branch at Stop
    hunks: frozenset[str]  # hashes of the changed lines that carry the fix


def judge(followed: Followed, log: list[Commit], since: datetime, now: datetime) -> SurvivalVerdict:
    """Judge from the default branch's commits after the session, oldest first.

    Landed: a session commit, or a commit adding the fix's lines (a squash merge), reached the
    branch. Reverted: a later commit says it reverts one of those, or removes every one of the
    fix's lines again. The first revert decides.
    """
    landing = set(followed.on_default)
    live = set(followed.hunks) if landing else set()
    for commit in log:
        if commit.sha in followed.commits or commit.added & followed.hunks:
            landing.add(commit.sha)
        had = bool(live)
        live = (live - commit.removed) | (commit.added & followed.hunks)
        if landing and (commit.reverts & landing or (had and not live)):
            return SurvivalVerdict(
                landed=True, reverted=True, survived_days=_days(since, commit.at)
            )
    if not landing:
        return SurvivalVerdict(landed=False, reverted=False, survived_days=None)
    return SurvivalVerdict(landed=True, reverted=False, survived_days=_days(since, now))


def _days(since: datetime, until: datetime) -> int:
    return max((until - since).days, 0)
