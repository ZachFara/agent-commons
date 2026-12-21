"""Recoveries: the same check fails, the code changes, then it passes (MIT-945, DESIGN.md §5).

A recovery is the hooks' own evidence that the agent solved something non-trivial, so it can
trigger capture without the agent deciding to propose. Over a task's events, in order:

- A *check* is what failed and later passed, matched five ways (design note section 8):
  the same test id; the same command key (`domain/commands.py`); the same error signature,
  across commands with different keys; and, for a command whose key no failing check has,
  the agent's stated intent (the same Bash description as a failing command's, MIT-1031),
  then the learned matcher (`domain/matcher.py`, MIT-946) saying it repeats one. A
  command is a check only if it runs a program that doesn't fail with nothing wrong (`grep`,
  `ls` and plumbing are not checks).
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

import hashlib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal, get_args

from commons.domain.errors import InvalidInputError
from commons.domain.matcher import MATCHER_VERSION, Attempt, same_check, same_intent
from commons.domain.models import model_name
from commons.domain.retries import parse_command

CheckKind = Literal["test", "command"]  # mirrors recovery_check_kind
# mirrors recovery_match
MatchKind = Literal["test_id", "command_key", "error_signature", "description", "classifier"]
CaptureStatus = Literal["pending", "skipped", "forked", "captured", "declined", "failed"]
CaptureTrigger = Literal["fork", "off"]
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
    """The `capture` section of the commons config (INSTALL.md).

    `enabled`, `min_failures`, `window_minutes` and `match_description` (whether a command
    joins a failing one by the same stated intent, MIT-1031) tune detection, which a hosted
    server runs too. The rest is the capture fork (MIT-947), which runs on the user's machine
    whatever the store (MIT-1021): `trigger` (`fork`, the default, or `off`), how many forks a
    rolling day may start, the fewest attempts a recovery needs to be forked, and the fork's
    model (None: the session's own, so its cache is reused).
    `variants` (MIT-948) are the `capture.configs` a `capture.randomize` config assigns
    sessions from; `for_session` picks one.
    """

    enabled: bool = True
    min_failures: int = 2
    window_minutes: int = 60
    match_description: bool = True
    trigger: CaptureTrigger = "fork"
    max_forks_per_day: int = 5
    min_attempts: int = 2
    model: str | None = None
    variants: tuple["CaptureConfig", ...] = ()

    def for_session(self, session_id: str) -> "CaptureConfig":
        """Return the config this session runs under: one variant, the same on every call."""
        if not self.variants:
            return self
        digest = hashlib.sha256(session_id.encode()).digest()
        return self.variants[int.from_bytes(digest[:8]) % len(self.variants)]

    def shared(self) -> dict[str, object]:
        """Return what a hosted server is sent at Stop: detection, and what the task records."""
        model = {} if self.model is None else {"model": self.model}
        sent: dict[str, object] = {
            "enabled": self.enabled,
            "min_failures": self.min_failures,
            "window_minutes": self.window_minutes,
            "trigger": self.trigger,
            **model,
        }
        if not self.match_description:  # sent only when off: servers before MIT-1031 refuse it
            sent["match_description"] = False
        return sent


# What a capture config records (MIT-948): named settings and our own version ids, never paths
# or free text from a user's config. `capture_record` drops every other key.
CAPTURE_RECORD_FIELDS = (
    "min_failures",
    "window_minutes",
    "match_description",
    "trigger_type",
    "capture_prompt_version",
    "checklist_version",
    "matcher_version",
    "error_signature_version",
    "model",
)
# What one of `capture.configs` may set: only settings the record names, so variants differ
# by hash.
_VARIANT_KEYS = frozenset(
    {"min_failures", "window_minutes", "match_description", "trigger", "model"}
)
MAX_VARIANTS = 20


def capture_record(fields: Mapping[str, object]) -> dict[str, object]:
    """Keep the allow-listed fields that are set, dropping unknown keys and None values."""
    return {key: fields[key] for key in CAPTURE_RECORD_FIELDS if fields.get(key) is not None}


def capture_record_hash(record: Mapping[str, object]) -> str:
    """SHA-256 of the record's canonical JSON: key order never matters, every value does."""
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


_LIMITS = {
    "min_failures": (1, 20),
    "window_minutes": (1, 24 * 60),
    "max_forks_per_day": (1, 100),
    "min_attempts": (1, 20),
}


def capture_config(raw: object) -> CaptureConfig:
    """Parse a config's `capture` object over the defaults; InvalidInputError if malformed."""
    if raw is None:
        return CaptureConfig()
    keys = {"enabled", "match_description", "trigger", "model", "randomize", "configs", *_LIMITS}
    if not isinstance(raw, dict) or not set(raw) <= keys:
        msg = (
            "capture must be an object with enabled, match_description, trigger, model, "
            f"randomize, configs, {', '.join(_LIMITS)}."
        )
        raise InvalidInputError(msg)
    trigger = raw.get("trigger", CaptureConfig.trigger)
    if trigger not in get_args(CaptureTrigger):
        msg = "capture.trigger must be fork or off."
        raise InvalidInputError(msg)
    model = raw.get("model")
    if model is not None and (not isinstance(model, str) or model_name(model) != model):
        msg = "capture.model must be a model id, such as claude-sonnet-4-5."
        raise InvalidInputError(msg)
    counts: dict[str, int] = {}
    for key, (low, high) in _LIMITS.items():
        value = raw.get(key, getattr(CaptureConfig, key))
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            msg = f"capture.{key} must be a whole number from {low} to {high}."
            raise InvalidInputError(msg)
        counts[key] = value
    return CaptureConfig(
        _flag(raw, "enabled"),
        counts["min_failures"],
        counts["window_minutes"],
        _flag(raw, "match_description"),
        trigger,
        counts["max_forks_per_day"],
        counts["min_attempts"],
        model,
        _variants(raw),
    )


def _flag(raw: dict[str, object], key: str) -> bool:
    """Return a true-or-false setting, true when absent."""
    value = raw.get(key, True)
    if not isinstance(value, bool):
        msg = f"capture.{key} must be true or false."
        raise InvalidInputError(msg)
    return value


def _variants(raw: dict[str, object]) -> tuple[CaptureConfig, ...]:
    """Parse `capture.configs` when `capture.randomize` is true: each over the rest of `raw`."""
    randomize = raw.get("randomize", False)
    if not isinstance(randomize, bool):
        msg = "capture.randomize must be true or false."
        raise InvalidInputError(msg)
    if not randomize:
        return ()
    configs = raw.get("configs")
    if not isinstance(configs, list) or not 1 <= len(configs) <= MAX_VARIANTS:
        msg = f"capture.configs must be a list of 1 to {MAX_VARIANTS} objects to randomize."
        raise InvalidInputError(msg)
    base = {key: value for key, value in raw.items() if key not in {"randomize", "configs"}}
    variants = []
    for variant in configs:
        if not isinstance(variant, dict) or not set(variant) <= _VARIANT_KEYS:
            msg = f"Each of capture.configs may set only {', '.join(sorted(_VARIANT_KEYS))}."
            raise InvalidInputError(msg)
        variants.append(capture_config(base | variant))
    return tuple(variants)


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
    matcher_version: int | None = None  # domain/matcher.py's, when matched by the classifier


@dataclass(frozen=True)
class CaptureWindow:
    """A stored recovery as the capture fork sees it (MIT-947).

    The session to fork, and what the hooks recorded about the check in the task's own events.
    """

    session_id: str
    check_kind: CheckKind
    attempts: int
    first_failed_at: datetime
    passed_at: datetime
    command: str | None  # the passing command's key
    errors: tuple[str, ...]  # "<type>: <message template>" of its error signatures
    model: str | None  # the session's observed model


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
    description_words: frozenset[str] = frozenset()

    def attempt(self) -> Attempt:
        """Return the run as the learned matcher reads it."""
        tests = self.failed_tests | self.passed_tests
        return Attempt(
            self.key, self.at, self.description_words, self.signature, tests, self.is_test
        )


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
    joined: dict[str, MatchKind] = field(default_factory=dict)  # other keys: how each matched
    failed_runs: set[datetime] = field(default_factory=set)
    last: _Run | None = None  # its latest failure, which the matcher compares a new run with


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
            # no failing episodes here: a pass counts under its own command key, not a matched one
            for run in stream:
                for check, failed in _results(run, {}) if isinstance(run, _Run) else []:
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


@dataclass(frozen=True)
class CheckRun:
    """One command run as checks: each check it failed (True) or passed (False)."""

    at: datetime
    results: Mapping[Check, bool]
    signature: str | None  # the error signature hash of its failure, if it has one


def check_runs(events: Sequence[TaskEvent]) -> list[CheckRun]:
    """Every command run in the events, oldest first, under the recoveries' check identity."""
    tests = _tests(events)
    runs = [_run(e, tests.get(e.data.get("at"), {})) for e in events if e.kind == "command_run"]
    # No failing episodes: the event rule matches commands by their own key, not the classifier.
    return [CheckRun(run.at, dict(_results(run, {})), run.signature) for run in runs]


def _tests(events: Sequence[TaskEvent]) -> dict[object, Mapping[str, object]]:
    """Test runs by the hook's time, which their command run shares."""
    return {event.data.get("at"): event.data for event in events if event.kind == "test_run"}


def _streams(events: list[TaskEvent]) -> dict[str | None, list[_Run | _Edit]]:
    """Each agent's runs and edits (None: the main agent), a test run joined to its command."""
    tests = _tests(events)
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
        description_words=_ids(event.data.get("description_words")),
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
        closed = _apply(item, failing, by_description=config.match_description)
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


def _apply(run: _Run, failing: dict[Check, _Episode], *, by_description: bool) -> list[_Episode]:
    """Count the run's failures into their episodes; return the episodes its passes close."""
    closed: list[_Episode] = []
    for check, failed in _results(run, failing, by_description=by_description):
        if failed:
            _fail(failing, check, run)
        elif check in failing:
            episode = failing.pop(check)
            if check[0] == "command_key" and check[1] != run.key:
                _weaken(episode, run.key)  # the pass's key joined by description or matcher
            closed.append(episode)
    # A signature's or command's episode passes when a check that failed in the same runs
    # passes: the same failures were fixed (a narrower test command before the full one).
    # A signature's episode also passes when one of its commands does.
    fixed = {at for episode in closed for at in episode.failed_runs}
    for check, episode in list(failing.items()):
        passed = check[0] == "error_signature" and run.exit_code == 0 and run.key in episode.keys
        if check[0] != "test_id" and (passed or episode.failed_runs & fixed):
            closed.append(failing.pop(check))
    return closed


def _results(
    run: _Run, failing: dict[Check, _Episode], *, by_description: bool = True
) -> list[tuple[Check, bool]]:
    """Each check the run failed (True) or passed (False)."""
    results: list[tuple[Check, bool]] = [(("test_id", t), True) for t in run.failed_tests]
    results += [(("test_id", test), False) for test in run.passed_tests]
    if run.exit_code is not None and _is_check(run.key):
        results.append(
            (_command_check(run, failing, by_description=by_description), run.exit_code != 0)
        )
        if run.exit_code != 0 and run.signature:
            results.append((("error_signature", run.signature), True))
    return results


def _command_check(run: _Run, failing: dict[Check, _Episode], *, by_description: bool) -> Check:
    """Return the run's command check: its own key's, or a failing command's it repeats.

    A command whose key no failing check has goes to a failing command whose latest failure
    the agent described in the same words (when `capture.match_description` is on), else to
    the one the learned matcher scores highest, if any clears its threshold. Later runs of its
    key join that episode without asking again. An episode any such run fails or passes in is
    matched by the least reliable of those steps, whichever key its pass has.
    """
    own: Check = ("command_key", run.key)
    commands = {check: e for check, e in failing.items() if check[0] == "command_key"}
    if own in commands:
        return own
    if joined := [check for check, episode in commands.items() if run.key in episode.keys]:
        return joined[0]
    repeated = _repeated(run, commands, by_description=by_description)
    if repeated is None:
        return own
    check, kind = repeated
    commands[check].joined[run.key] = kind
    return check


def _repeated(
    run: _Run, commands: dict[Check, _Episode], *, by_description: bool
) -> tuple[Check, MatchKind] | None:
    """Return the failing command the run repeats: the same stated intent, then the matcher."""
    for check, episode in commands.items():
        last = episode.last
        if by_description and last is not None and same_intent(last.attempt(), run.attempt()):
            return check, "description"
    scored = [
        (found, check)
        for check, episode in commands.items()
        if episode.last is not None
        and (
            found := same_check(episode.last.attempt(), run.attempt(), code_changed=episode.changed)
        )
        is not None
    ]
    return (max(scored)[1], "classifier") if scored else None


def _weaken(episode: _Episode, key: str) -> None:
    """Name the episode by the least reliable step that joined a run of `key` to it."""
    kind = episode.joined[key]
    if _PREFERENCE.index(kind) > _PREFERENCE.index(episode.matched_by):
        episode.matched_by = kind


def _fail(failing: dict[Check, _Episode], check: Check, run: _Run) -> None:
    """Open the check's episode, or count a new attempt if a file changed since its failure."""
    episode = failing.get(check)
    if episode is None:
        failing[check] = episode = _Episode(check[0], check[1], run.at)
    elif episode.changed:
        episode.attempts += 1
        episode.changed = False
    if check[0] == "command_key" and check[1] != run.key:
        _weaken(episode, run.key)  # the description or the matcher sent this failure here
    episode.keys.add(run.key)
    episode.failed_runs.add(run.at)
    episode.last = run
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
        matcher_version=MATCHER_VERSION if _PREFERENCE[best] == "classifier" else None,
    )
