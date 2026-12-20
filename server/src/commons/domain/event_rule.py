"""Attribution model A, the event rule (MIT-959; design note section 16).

Credit an entry only when it was shown while a check was failing, the agent then touched what
the entry points to (its anchors, `domain/anchors.py`), and that same check passed:

- helpful: a check K was failing when the entry was retrieved; within the window the agent
  touched an anchor; and a later run of K, inside the window, passed.
- harmful: an anchor was touched and K's next run failed with an error signature K had not
  shown before, or K kept failing until the window closed.
- ignored: the window closed (or K passed first) with no anchor touched: no credit either way.
- unknown: the entry has no anchors, no check was failing, K never ran again after the touch,
  or the window is still open (a session that ends inside it stays unknown).

K is every check failing at the retrieval, under the recovery detector's identity: the failing
test ids and command keys. A run is judged on the test ids of K it reports, else on its command
key, so a passing rerun that lists no test ids still passes K, as it closes the recovery
detector's command-key episode. Error signatures only tell a new failure from the old one,
since no run ever passes one.
The window closes `minutes` after the retrieval or when the user's `turns`+1-th prompt after
it arrives, whichever comes first.

The client finds when an anchor was first touched (`anchors_touched_at`), since it alone has
paths and commands in the clear; the store judges against the task's check runs.
"""

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import PurePosixPath

from commons.domain.anchors import Anchor
from commons.domain.commands import UNPARSED, command_key
from commons.domain.lockfiles import is_lockfile
from commons.domain.outcomes import VerdictResult
from commons.domain.recoveries import Check, CheckRun, TaskEvent, check_runs
from commons.domain.usage import Evidence

EVENT_RULE_VERSION = "event-rule-v1"

_INSTALLS = frozenset({"install", "add", "i"})
_MANIFESTS = frozenset(
    ("pyproject.toml", "setup.py", "setup.cfg", "package.json", "Cargo.toml", "go.mod", "Gemfile")
)
_PACKAGE_NAME = re.compile(r"[a-z0-9][\w.-]*", re.IGNORECASE)


@dataclass(frozen=True)
class EventWindow:
    """How long after a retrieval its anchors may be touched and its check may pass."""

    turns: int = 5
    minutes: int = 30


@dataclass(frozen=True)
class EventVerdict:
    """The event rule's verdict on one retrieval, and why."""

    result: VerdictResult
    reason: str
    anchors_touched: bool | None = None
    check_passed: bool | None = None
    attempts_after: int | None = None  # K's failed runs after the retrieval, until it passed


def anchors_touched_at(anchors: Sequence[Anchor], evidence: Iterable[Evidence]) -> datetime | None:
    """Return when the agent first touched one of the anchors, from the client's evidence.

    A file: an edit to that repo-relative path. A command: a command whose key has every word
    of the anchored key. A package: an install naming it, or an edit to a dependency manifest
    or lockfile that names it. A flag: a command or code edit that contains it.
    """
    times = [item.at for item in evidence if item.at and any(_touches(a, item) for a in anchors)]
    return min(times, default=None)


def _touches(anchor: Anchor, item: Evidence) -> bool:
    value = str(anchor.get("value") or "")
    matchers = _EDIT_MATCHES if item.path is not None else _COMMAND_MATCHES
    matches = matchers.get(str(anchor.get("kind")))
    return bool(value) and matches is not None and matches(value, item)


def _edits_file(value: str, item: Evidence) -> bool:
    path = PurePosixPath(str(item.path).replace("\\", "/")).as_posix()
    return path == value or path.endswith(f"/{value}")


def _edits_manifest(value: str, item: Evidence) -> bool:
    name = PurePosixPath(str(item.path).replace("\\", "/")).name
    return (name in _MANIFESTS or is_lockfile(name)) and _mentions(item.text, value)


def _edits_flag(value: str, item: Evidence) -> bool:
    return item.counts() and _mentions(item.text, value)


def _runs_command(value: str, item: Evidence) -> bool:
    return set(value.split()) <= set(_key_words(item.text))


def _installs(value: str, item: Evidence) -> bool:
    words = _key_words(item.text)
    names = {m.group().lower() for word in words[2:] if (m := _PACKAGE_NAME.match(word))}
    return len(words) > 1 and words[1] in _INSTALLS and value.lower() in names


def _runs_flag(value: str, item: Evidence) -> bool:
    return _mentions(item.text, value)


def _key_words(command: str) -> list[str]:
    key = command_key(command)
    return [] if key == UNPARSED else key.split()


def _mentions(text: str, token: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(token)}(?![\w-])", text, re.IGNORECASE) is not None


_Match = Callable[[str, Evidence], bool]
_EDIT_MATCHES: dict[str, _Match] = {
    "file": _edits_file,
    "package": _edits_manifest,
    "flag": _edits_flag,
}
_COMMAND_MATCHES: dict[str, _Match] = {
    "command": _runs_command,
    "package": _installs,
    "flag": _runs_flag,
}


def judge(
    events: Sequence[TaskEvent],
    retrieved_at: datetime,
    touched_at: datetime | None,
    now: datetime,
    *,
    anchored: bool,
    window: EventWindow | None = None,
) -> EventVerdict:
    """Judge one retrieval by the event rule over its task's events (oldest first)."""
    if not anchored:
        return EventVerdict("unknown", "no_anchors")
    runs = check_runs(events)
    failing, seen = _failing(runs, retrieved_at)
    if not failing:
        return EventVerdict("unknown", "no_failing_check")
    closes = _closes(events, retrieved_at, window or EventWindow())
    k_runs = [
        _KRun(run.at, failed, run.signature)
        for run in runs
        if retrieved_at < run.at <= closes and (failed := _failed(run, failing)) is not None
    ]
    return _Followed(k_runs, frozenset(seen), closes, now).verdict(touched_at)


@dataclass(frozen=True)
class _KRun:
    at: datetime
    failed: bool
    signature: str | None


@dataclass(frozen=True)
class _Followed:
    """K's runs inside the window, and whether the window has closed by `now`."""

    k_runs: list[_KRun]
    seen: frozenset[str]  # signatures K showed before the retrieval
    closes: datetime
    now: datetime

    def verdict(self, touched_at: datetime | None) -> EventVerdict:
        first_pass = next((run.at for run in self.k_runs if not run.failed), None)
        if (
            touched_at is None
            or touched_at > self.closes
            or (first_pass or touched_at) < touched_at
        ):
            if self.now > self.closes or first_pass is not None:
                return EventVerdict("ignored", "anchors_not_touched", anchors_touched=False)
            return EventVerdict("unknown", "window_open", anchors_touched=False)
        return self._after_touch(touched_at, first_pass)

    def _after_touch(self, touched_at: datetime, first_pass: datetime | None) -> EventVerdict:
        after = [run for run in self.k_runs if run.at > touched_at]
        end = first_pass or self.closes
        attempts = sum(1 for run in self.k_runs if run.failed and run.at < end)
        new_failure = (
            bool(after) and after[0].failed and after[0].signature not in {None, *self.seen}
        )
        if new_failure or (first_pass is None and after and self.now > self.closes):
            reason = "new_failure" if new_failure else "still_failing"
            return EventVerdict(
                "harmful", reason, anchors_touched=True, check_passed=False, attempts_after=attempts
            )
        if first_pass is not None:
            return EventVerdict(
                "helpful",
                "check_passed",
                anchors_touched=True,
                check_passed=True,
                attempts_after=attempts,
            )
        reason = "window_open" if self.now <= self.closes else "not_rerun"
        return EventVerdict("unknown", reason, anchors_touched=True)


def _failing(runs: list[CheckRun], before: datetime) -> tuple[set[Check], set[str]]:
    """Return K, the checks failing at `before`, and the signatures their failures showed."""
    last: dict[Check, bool] = {}
    for run in runs:
        if run.at < before:
            last.update(run.results)
    checks = {check for check, failed in last.items() if failed and check[0] != "error_signature"}
    seen = {
        run.signature for run in runs if run.at < before and run.signature and _failed(run, checks)
    }
    return checks, seen


def _failed(run: CheckRun, checks: set[Check]) -> bool | None:
    """Whether the run failed K: on K's test ids it reports, else on its K command key.

    None: the run reports none of K.
    """
    found = {check: failed for check, failed in run.results.items() if check in checks}
    tests = [failed for check, failed in found.items() if check[0] == "test_id"]
    results = tests or list(found.values())
    return any(results) if results else None


def _closes(events: Sequence[TaskEvent], retrieved_at: datetime, window: EventWindow) -> datetime:
    prompts = sorted(
        event.at for event in events if event.kind == "prompt" and event.at > retrieved_at
    )
    limit = retrieved_at + timedelta(minutes=window.minutes)
    return min(limit, prompts[window.turns]) if len(prompts) > window.turns else limit
