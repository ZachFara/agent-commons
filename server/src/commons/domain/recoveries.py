"""Recoveries: the same check fails, the code changes, then it passes (MIT-945, DESIGN.md §5).

A recovery is the hooks' own evidence that the agent solved something non-trivial, so it can
trigger capture without the agent deciding to propose. Over a task's events, in order:

- A *check* is what failed and later passed, matched three ways (design note section 8):
  the same test id; the same command key (`domain/commands.py`); the same error signature,
  across commands with different keys. A command is a check only if it runs a program that
  doesn't fail with nothing wrong (`grep`, `ls` and plumbing are not checks).
- A failure is a new *attempt* only if a file changed since the check's previous failure:
  rerunning without an edit adds nothing.
- The check passes: with at least `min_failures` attempts and a change since the last
  failure, that is a recovery; with no change since the last failure, the check is *flaky*.
  Every episode one passing run closes becomes one row, named by its most reliable match.
- Episodes never span a user prompt or more than `window_minutes`, and each subagent
  (`agent_id` on its events) is tracked apart from the main agent and from the others.
- An episode with at least `min_failures` attempts that ends without a pass (at a prompt,
  past the window, or still failing) is *abandoned*: difficulty counts it as censored
  (MIT-964). One that shared a failing run with a check that passed is not, nor one whose
  check or failing command passes anywhere later in the task (after a prompt, say).
"""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal, get_args

from commons.domain.errors import InvalidInputError
from commons.domain.retries import parse_command

CheckKind = Literal["test", "command"]  # mirrors recovery_check_kind
MatchKind = Literal["test_id", "command_key", "error_signature"]  # mirrors recovery_match
CaptureStatus = Literal["pending", "skipped", "forked", "captured", "declined", "failed"]
_PREFERENCE: tuple[MatchKind, ...] = get_args(MatchKind)  # most reliable first
Check = tuple[MatchKind, str]


@dataclass(frozen=True)
class TaskEvent:
    """One thing the task's hooks saw: a task event's kind (or `search`), time and data."""

    kind: str
    at: datetime
    data: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class CaptureConfig:
    """The `capture` section of the commons config (INSTALL.md)."""

    enabled: bool = True
    min_failures: int = 2
    window_minutes: int = 60


_LIMITS = {"min_failures": (1, 20), "window_minutes": (1, 24 * 60)}


def capture_config(raw: object) -> CaptureConfig:
    """Parse a config's `capture` object over the defaults; InvalidInputError if malformed."""
    if raw is None:
        return CaptureConfig()
    if not isinstance(raw, dict) or not set(raw) <= {"enabled", *_LIMITS}:
        msg = "capture must be an object with enabled, min_failures and window_minutes."
        raise InvalidInputError(msg)
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        msg = "capture.enabled must be true or false."
        raise InvalidInputError(msg)
    counts: dict[str, int] = {}
    for key, (low, high) in _LIMITS.items():
        value = raw.get(key, getattr(CaptureConfig, key))
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            msg = f"capture.{key} must be a whole number from {low} to {high}."
            raise InvalidInputError(msg)
        counts[key] = value
    return CaptureConfig(enabled, counts["min_failures"], counts["window_minutes"])


@dataclass(frozen=True)
class Recovery:
    """A check that failed and then passed: a recovery, or a flaky check if `flaky`."""

    check_kind: CheckKind
    check_key: str  # the test ids, command key or error signature hash; the store hashes it
    matched_by: MatchKind
    attempts: int  # distinct failures: a file changed before each one after the first
    first_failed_at: datetime
    passed_at: datetime
    flaky: bool  # passed with no file change since the last failure
    subagent: bool
    searched: bool  # the task searched Commons between the first failure and the pass
    error_signatures: frozenset[str]  # hashes seen on its failures
    files: frozenset[str]  # path hashes changed while it was failing
    command_length: int  # of the passing command's key


@dataclass(frozen=True)
class Abandoned:
    """An error signature still failing when its episode ended with no pass (censored)."""

    error_signature: str
    attempts: int
    first_failed_at: datetime
    last_failed_at: datetime
    subagent: bool


@dataclass(frozen=True)
class RecoveryCounts:
    """Recoveries and flaky checks over a period, for the status command and the dashboard."""

    recoveries: int
    flaky: int
    searched: int  # recoveries during which the task searched Commons

    def flaky_share(self) -> float | None:
        """Flaky checks as a share of every check that failed and then passed."""
        total = self.recoveries + self.flaky
        return self.flaky / total if total else None

    def searched_share(self) -> float | None:
        """Return the share of recoveries the agent had already searched Commons for."""
        return self.searched / self.recoveries if self.recoveries else None


@dataclass(frozen=True)
class _Run:
    at: datetime
    key: str
    exit_code: int | None
    is_test: bool
    failed_tests: frozenset[str]
    passed_tests: frozenset[str]
    signature: str | None


@dataclass(frozen=True)
class _Edit:
    at: datetime
    path: str


@dataclass
class _Episode:
    """A check failing: since when, how many attempts, and what changed meanwhile."""

    matched_by: MatchKind
    key: str
    first_failed_at: datetime
    attempts: int = 1
    changed: bool = False  # a file changed since the last failure
    files: set[str] = field(default_factory=set)
    signatures: set[str] = field(default_factory=set)
    keys: set[str] = field(default_factory=set)  # command keys that failed in it
    failed_runs: set[datetime] = field(default_factory=set)


def detect_episodes(
    events: Sequence[TaskEvent], config: CaptureConfig | None = None
) -> tuple[list[Recovery], list[Abandoned]]:
    """Return a task's recoveries and flaky checks, and its abandoned checks.

    Events come oldest first; recoveries come by pass, abandoned checks by first failure.
    """
    config = config or CaptureConfig()
    searches = [event.at for event in events if event.kind == "search"]
    found: list[Recovery] = []
    ended: list[tuple[list[_Episode], bool]] = []
    last_pass: dict[Check, datetime] = {}  # each check's latest pass in the whole task
    for segment in _segments(events):
        for agent, stream in _streams(segment).items():
            passed, dropped = _stream_recoveries(
                stream, config, searches, subagent=agent is not None
            )
            found += passed
            ended.append((dropped, agent is not None))
            for run in stream:
                for check, failed in _results(run) if isinstance(run, _Run) else []:
                    if not failed:
                        last_pass[check] = max(run.at, last_pass.get(check, run.at))
    abandoned: list[Abandoned] = []
    for dropped, subagent in ended:
        # As in _apply: an episode sharing a failing run with one that passed later was fixed.
        fixed = {at for e in dropped if _passed_later(e, last_pass) for at in e.failed_runs}
        kept = [e for e in dropped if not e.failed_runs & fixed]
        abandoned += _abandoned(kept, config, subagent=subagent)
    return (
        sorted(found, key=lambda recovery: recovery.passed_at),
        sorted(abandoned, key=lambda item: (item.first_failed_at, item.error_signature)),
    )


def _segments(events: Sequence[TaskEvent]) -> Iterator[list[TaskEvent]]:
    """Split the events at each user prompt."""
    segment: list[TaskEvent] = []
    for event in events:
        if event.kind == "prompt":
            yield segment
            segment = []
        else:
            segment.append(event)
    yield segment


def _streams(events: list[TaskEvent]) -> dict[str | None, list[_Run | _Edit]]:
    """Each agent's runs and edits (None: the main agent), a test run joined to its command."""
    tests = {event.data.get("at"): event.data for event in events if event.kind == "test_run"}
    streams: dict[str | None, list[_Run | _Edit]] = {}
    for event in events:
        agent = event.data.get("agent_id")
        stream = streams.setdefault(agent if isinstance(agent, str) else None, [])
        if event.kind == "file_change":
            stream.append(_Edit(event.at, str(event.data.get("path_sha256"))))
        elif event.kind == "command_run":
            stream.append(_run(event, tests.get(event.data.get("at"), {})))
    return streams


def _run(event: TaskEvent, test: Mapping[str, object]) -> _Run:
    code = event.data.get("exit_code")
    signature = test.get("error_signature")
    found = signature.get("hash") if isinstance(signature, dict) else None
    return _Run(
        at=event.at,
        key=str(event.data.get("key", "")),
        exit_code=code if isinstance(code, int) else None,
        is_test=event.data.get("is_test") is True,
        failed_tests=_ids(test.get("failed_tests")),
        passed_tests=_ids(test.get("passed_tests")),
        signature=found if isinstance(found, str) else None,
    )


def _ids(value: object) -> frozenset[str]:
    return frozenset(str(test) for test in value) if isinstance(value, list) else frozenset()


def _stream_recoveries(
    stream: list[_Run | _Edit], config: CaptureConfig, searches: list[datetime], *, subagent: bool
) -> tuple[list[Recovery], list[_Episode]]:
    """Return the stream's recoveries, and the episodes that ended without a pass."""
    failing: dict[Check, _Episode] = {}
    window = timedelta(minutes=config.window_minutes)
    found: list[Recovery] = []
    dropped: list[_Episode] = []
    fixed: set[datetime] = set()  # failing runs of every episode a pass closed
    for item in stream:
        if isinstance(item, _Edit):
            for episode in failing.values():
                episode.changed = True
                episode.files.add(item.path)
            continue
        for check, episode in list(failing.items()):
            if item.at - episode.first_failed_at > window:
                dropped.append(failing.pop(check))
        closed = _apply(item, failing)
        fixed.update(at for episode in closed for at in episode.failed_runs)
        recovery = _recovery(closed, item, config, searches)
        if recovery is not None:
            found.append(replace(recovery, subagent=subagent))
    # A test the runner never lists as passed stays open after its command passes: not abandoned.
    dropped += failing.values()
    return found, [episode for episode in dropped if not episode.failed_runs & fixed]


def _passed_later(episode: _Episode, last_pass: Mapping[Check, datetime]) -> bool:
    """Whether its check, or a command that failed in it, passed after its last failure."""
    last_failure = max(episode.failed_runs)
    checks = [(episode.matched_by, episode.key), *(("command_key", k) for k in episode.keys)]
    return any(last_pass.get(check, last_failure) > last_failure for check in checks)


def _abandoned(
    episodes: list[_Episode], config: CaptureConfig, *, subagent: bool
) -> list[Abandoned]:
    """One abandoned check per error signature the dropped episodes failed with."""
    by_signature: dict[str, list[_Episode]] = {}
    for episode in episodes:
        if episode.attempts >= config.min_failures:
            for signature in episode.signatures:
                by_signature.setdefault(signature, []).append(episode)
    return [
        Abandoned(
            error_signature=signature,
            attempts=max(e.attempts for e in group),
            first_failed_at=min(e.first_failed_at for e in group),
            last_failed_at=max(max(e.failed_runs) for e in group),
            subagent=subagent,
        )
        for signature, group in by_signature.items()
    ]


def _apply(run: _Run, failing: dict[Check, _Episode]) -> list[_Episode]:
    """Count the run's failures into their episodes; return the episodes its passes close."""
    closed: list[_Episode] = []
    for check, failed in _results(run):
        if failed:
            _fail(failing, check, run)
        elif check in failing:
            closed.append(failing.pop(check))
    # A signature's or command's episode passes when a check that failed in the same runs
    # passes: the same failures were fixed (a narrower test command before the full one).
    # A signature's episode also passes when one of its commands does.
    fixed = {at for episode in closed for at in episode.failed_runs}
    for check, episode in list(failing.items()):
        passed = check[0] == "error_signature" and run.exit_code == 0 and run.key in episode.keys
        if check[0] != "test_id" and (passed or episode.failed_runs & fixed):
            closed.append(failing.pop(check))
    return closed


def _results(run: _Run) -> list[tuple[Check, bool]]:
    """Each check the run failed (True) or passed (False)."""
    results: list[tuple[Check, bool]] = [(("test_id", t), True) for t in run.failed_tests]
    results += [(("test_id", test), False) for test in run.passed_tests]
    if run.exit_code is not None and _is_check(run.key):
        results.append((("command_key", run.key), run.exit_code != 0))
        if run.exit_code != 0 and run.signature:
            results.append((("error_signature", run.signature), True))
    return results


def _fail(failing: dict[Check, _Episode], check: Check, run: _Run) -> None:
    """Open the check's episode, or count a new attempt if a file changed since its failure."""
    episode = failing.get(check)
    if episode is None:
        failing[check] = episode = _Episode(check[0], check[1], run.at)
    elif episode.changed:
        episode.attempts += 1
        episode.changed = False
    episode.keys.add(run.key)
    episode.failed_runs.add(run.at)
    if run.signature:
        episode.signatures.add(run.signature)


def _is_check(key: str) -> bool:
    """Whether a command key runs a program that fails only when something is wrong."""
    parsed = parse_command(key)
    return bool(parsed.programs) and not parsed.expected_to_fail


def _recovery(
    closed: list[_Episode], run: _Run, config: CaptureConfig, searches: list[datetime]
) -> Recovery | None:
    """Return one row for the episodes a passing run closed, under their best match."""
    real = [e for e in closed if e.changed and e.attempts >= config.min_failures]
    chosen = real or [e for e in closed if not e.changed]
    if not chosen:
        return None
    best = min(_PREFERENCE.index(e.matched_by) for e in chosen)
    same = [e for e in chosen if _PREFERENCE.index(e.matched_by) == best]
    first = min(e.first_failed_at for e in same)
    return Recovery(
        check_kind="test" if run.is_test else "command",
        check_key="\n".join(sorted(e.key for e in same)),
        matched_by=_PREFERENCE[best],
        attempts=max(e.attempts for e in same),
        first_failed_at=first,
        passed_at=run.at,
        flaky=not real,
        subagent=False,
        searched=any(first <= at <= run.at for at in searches),
        error_signatures=frozenset().union(*(e.signatures for e in closed)),
        files=frozenset().union(*(e.files for e in same)),
        command_length=len(run.key),
    )
