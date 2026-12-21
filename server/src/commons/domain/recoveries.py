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
- A failure is a new *attempt* only if something changed since the check's previous failure:
  a file (by an edit tool or a Bash command), the environment (an install, config, login or
  restart), or, for a non-test command, the command itself (MIT-1033). Rerunning without a
  change adds nothing, and nor does a Bash change repeated as it was.
- A test run covers a narrower failing run of its runner (`pytest tests` covers
  `pytest tests/a.py`), and a failing non-test command joins a changed version of itself.
- Each matching step can be switched off (`capture.matching`, `MATCHING_STEPS`).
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
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal, get_args

from commons.domain.errors import InvalidInputError
from commons.domain.matcher import MATCHER_VERSION, Attempt, same_check, same_intent
from commons.domain.models import model_name
from commons.domain.retries import is_inspection, parse_command

CheckKind = Literal["test", "command"]  # mirrors recovery_check_kind
# mirrors recovery_match
MatchKind = Literal[
    "test_id", "command_key", "error_signature", "description", "classifier", "command_variant"
]
CaptureStatus = Literal["pending", "skipped", "forked", "captured", "declined", "failed"]
CaptureTrigger = Literal["fork", "off"]
_PREFERENCE: tuple[MatchKind, ...] = get_args(MatchKind)  # most reliable first
Check = tuple[MatchKind, str]
# Each step of matching attempts to the same check, and what counts as a change between them,
# can be switched off in `capture.matching` (MIT-1033); the stated-intent step (MIT-1031) by
# `capture.match_description`.
MatchingStep = Literal[
    "test_id",  # the same test id failed and then passed
    "command_key",  # the same normalized command (the next three extend its episodes)
    "learned_matcher",  # a rewritten command the learned matcher joins (MIT-946)
    "covering_runs",  # a test run joins the narrower failing run of its runner it covers
    "command_variants",  # a changed version of a failing non-test command
    "error_signature",  # the same error across different commands
    "bash_edits",  # files a Bash command writes count as a change
    "env_changes",  # installs, config, logins and restarts count as a change
]
MATCHING_STEPS: tuple[MatchingStep, ...] = get_args(MatchingStep)
ALL_STEPS = frozenset(MATCHING_STEPS)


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
    sessions from; `for_session` picks one. `matching` holds the matching steps switched on.
    """

    enabled: bool = True
    min_failures: int = 2
    window_minutes: int = 60
    match_description: bool = True
    trigger: CaptureTrigger = "fork"
    max_forks_per_day: int = 5
    min_attempts: int = 2  # `capture_config` defaults it to min_failures
    model: str | None = None
    variants: tuple["CaptureConfig", ...] = ()
    matching: frozenset[MatchingStep] = ALL_STEPS  # the steps switched on

    def for_session(self, session_id: str) -> "CaptureConfig":
        """Return the config this session runs under: one variant, the same on every call."""
        if not self.variants:
            return self
        digest = hashlib.sha256(session_id.encode()).digest()
        return self.variants[int.from_bytes(digest[:8]) % len(self.variants)]

    def shared(self) -> dict[str, object]:
        """Return what a hosted server is sent at Stop: detection, and what the task records.

        `match_description` and `matching` go only when a step is off: servers from before
        MIT-1031 and MIT-1033 refuse the keys.
        """
        model = {} if self.model is None else {"model": self.model}
        settings: dict[str, object] = {
            "enabled": self.enabled,
            "min_failures": self.min_failures,
            "window_minutes": self.window_minutes,
            "trigger": self.trigger,
            "min_attempts": self.min_attempts,
            **model,
        }
        if not self.match_description:
            settings["match_description"] = False
        if self.matching != ALL_STEPS:
            settings["matching"] = self.steps()
        return settings

    def steps(self) -> dict[str, bool]:
        """Return every matching step with whether it is on."""
        return {step: step in self.matching for step in MATCHING_STEPS}

    def steps_on(self) -> frozenset[str]:
        """Return the matching steps switched on, the stated-intent one (MIT-1031) among them."""
        return self.matching | ({"description"} if self.match_description else frozenset())


# What a capture config records (MIT-948): named settings and our own version ids, never paths
# or free text from a user's config. `capture_record` drops every other key.
CAPTURE_RECORD_FIELDS = (
    "min_failures",
    "min_attempts",
    "window_minutes",
    "matching",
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
    {"min_failures", "window_minutes", "match_description", "trigger", "model", "matching"}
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
    keys = {"enabled", "match_description", "trigger", "model", "randomize", "configs"}
    keys |= {"matching", *_LIMITS}
    if not isinstance(raw, dict) or not set(raw) <= keys:
        msg = (
            "capture must be an object with enabled, match_description, trigger, model, "
            f"randomize, configs, matching, {', '.join(_LIMITS)}."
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
        default = counts["min_failures"] if key == "min_attempts" else getattr(CaptureConfig, key)
        value = raw.get(key, default)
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
        _matching(raw.get("matching", {})),
    )


def _matching(raw: object) -> frozenset[MatchingStep]:
    """Parse `capture.matching`: steps to true or false, each on unless set false."""
    if not (
        isinstance(raw, dict)
        and set(raw) <= set(MATCHING_STEPS)
        and all(isinstance(on, bool) for on in raw.values())
    ):
        msg = f"capture.matching must map {', '.join(MATCHING_STEPS)} to true or false."
        raise InvalidInputError(msg)
    return frozenset(step for step in MATCHING_STEPS if raw.get(step, True))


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
    scopes: tuple[tuple[str, ...], ...] = ()  # keyed hashes of its test targets' ancestors
    excludes: bool = False  # a test run that may leave tests out (`--deselect`): scopes sent empty
    setup: str | None = None  # keyed hash of its launchers, assignments and `cd`s, and key
    target: str | None = None  # keyed hash of a non-test run's key without its options

    def attempt(self) -> Attempt:
        """Return the run as the learned matcher reads it."""
        tests = self.failed_tests | self.passed_tests
        return Attempt(
            self.key, self.at, self.description_words, self.signature, tests, self.is_test
        )

    def covers(self, other: "_Run") -> bool:
        """Whether this test run's targets include all of the other's, under the same runner."""
        own = {scope[-1] for scope in self.scopes}
        return bool(other.scopes) and all(own & set(scope) for scope in other.scopes)


@dataclass(frozen=True)
class _Edit:
    """A change: a file edit (`path`), or a Bash write or environment change (`repeat`).

    A Bash change the same as the previous one like it is a rerun, not a change.
    """

    at: datetime
    path: str | None
    repeat: tuple[str, str] | None = None  # what a rerun repeats: (kind and path, content)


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
    last: _Run | None = None  # its latest failure, which the matcher compares a new run with
    via: dict[str, MatchKind] = field(default_factory=dict)  # keys joined, and the step's kind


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
        for agent, stream in _streams(segment, config.matching).items():
            passed, dropped = _stream_recoveries(
                stream, config, searches, subagent=agent is not None
            )
            found += passed
            ended.append((dropped, agent is not None))
            # no failing episodes here: a pass counts under its own command key, not a matched one
            for run in stream:
                checks = _results(run, {}, config.matching) if isinstance(run, _Run) else []
                for check, failed in checks:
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


def _streams(
    events: list[TaskEvent], matching: frozenset[MatchingStep]
) -> dict[str | None, list[_Run | _Edit]]:
    """Each agent's runs and changes (None: the main agent), a test run joined to its command."""
    tests = _tests(events)
    streams: dict[str | None, list[_Run | _Edit]] = {}
    for event in events:
        agent = event.data.get("agent_id")
        stream = streams.setdefault(agent if isinstance(agent, str) else None, [])
        data = event.data
        path = str(data.get("path_sha256"))
        if event.kind == "file_change" and data.get("tool") != "Bash":
            stream.append(_Edit(event.at, path))
        elif event.kind == "file_change" and "bash_edits" in matching:
            stream.append(_Edit(event.at, path, (f"file {path}", str(data.get("content_sha256")))))
        elif event.kind == "env_change" and "env_changes" in matching:
            stream.append(_Edit(event.at, None, ("env", str(data.get("change_sha256")))))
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
        scopes=_scopes(event.data.get("scopes")),
        excludes=event.data.get("scopes") == [],
        setup=setup if isinstance(setup := event.data.get("setup"), str) else None,
        target=target if isinstance(target := event.data.get("target"), str) else None,
    )


def _scopes(value: object) -> tuple[tuple[str, ...], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(tuple(map(str, scope)) for scope in value if isinstance(scope, list) and scope)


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
    repeats: dict[str, str] = {}  # each kind of Bash change's latest
    for item in stream:
        if isinstance(item, _Edit):
            _change(item, failing, repeats)
            continue
        for check, episode in list(failing.items()):
            if item.at - episode.first_failed_at > window:
                dropped.append(failing.pop(check))
        closed = _apply(item, failing, config.steps_on())
        fixed.update(at for episode in closed for at in episode.failed_runs)
        recovery = _recovery(closed, item, config, searches)
        if recovery is not None:
            found.append(replace(recovery, subagent=subagent))
    # A test the runner never lists as passed stays open after its command passes: not abandoned.
    dropped += failing.values()
    return found, [episode for episode in dropped if not episode.failed_runs & fixed]


def _change(item: _Edit, failing: dict[Check, _Episode], repeats: dict[str, str]) -> None:
    """Mark every failing check changed, unless the change repeats the last of its kind."""
    if item.repeat is not None:
        kind, content = item.repeat
        if repeats.get(kind) == content:  # `sed -i ... && pytest`, rerun as it was
            return
        repeats[kind] = content
    for episode in failing.values():
        episode.changed = True
        if item.path is not None:
            episode.files.add(item.path)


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


def _apply(run: _Run, failing: dict[Check, _Episode], matching: frozenset[str]) -> list[_Episode]:
    """Count the run's failures into their episodes; return the episodes its passes close.

    A non-test command run differently from its check's last failure (another key, launcher,
    `VAR=value` or `cd`) is a changed attempt, when command variants are on.
    """
    closed: list[_Episode] = []
    for check, failed in _results(run, failing, matching):
        episode = failing.get(check)
        if episode is not None and "command_variants" in matching and _varied(run, episode):
            episode.changed = True
        if failed:
            _fail(failing, check, run)
        elif episode is not None:
            _name_join(failing.pop(check), run)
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
    run: _Run, failing: dict[Check, _Episode], matching: frozenset[str] = ALL_STEPS
) -> list[tuple[Check, bool]]:
    """Each check the run failed (True) or passed (False), by the steps switched on.

    A test run that exits 0 listing no test ids (`pytest -q`) passes the failing test ids
    whose last failing run it covers.
    """
    results: list[tuple[Check, bool]] = []
    if "test_id" in matching:
        results += [(("test_id", test), True) for test in run.failed_tests]
        results += [(("test_id", test), False) for test in run.passed_tests]
        quiet = run.exit_code == 0 and not run.failed_tests | run.passed_tests
        if quiet and run.is_test and "covering_runs" in matching:
            results += [
                (check, False)
                for check, episode in failing.items()
                if check[0] == "test_id" and episode.last is not None and run.covers(episode.last)
            ]
    if run.exit_code is not None and _is_check(run.key):
        if "command_key" in matching:
            checks = _command_checks(run, failing, matching)
            results += [(check, run.exit_code != 0) for check in checks]
        if "error_signature" in matching and run.exit_code != 0 and run.signature:
            results.append((("error_signature", run.signature), True))
    return results


def _command_checks(
    run: _Run, failing: dict[Check, _Episode], matching: frozenset[str]
) -> list[Check]:
    """Return the run's command checks: its own key's, or the failing commands' it repeats.

    A command whose key no failing check has joins, by the first step that finds one: the
    narrower failing runs of its test runner it covers; a failing command whose latest
    failure the agent described in the same words (MIT-1031); the failing command the learned
    matcher scores highest, if any clears its threshold; the latest failing non-test command
    with its key but for options (a variant). Later runs of its key join the same episode
    without asking again, and the episode is named by the least reliable step that joined a
    run to it.
    """
    own: Check = ("command_key", run.key)
    commands = {check: e for check, e in failing.items() if check[0] == "command_key"}
    # A run that may leave tests out (`jest --testPathIgnorePatterns a.test.js`) joins nothing.
    if own in commands or run.excludes:
        return [own]
    if joined := [check for check, e in commands.items() if run.key in e.keys | set(e.via)]:
        return joined[:1]
    steps: tuple[tuple[str, MatchKind, Callable[..., list[Check]]], ...] = (
        ("covering_runs", "command_key", _covered),
        ("description", "description", _described),
        ("learned_matcher", "classifier", _matched),
        ("command_variants", "command_variant", _variant_of),
    )
    for step, kind, find in steps:
        if step in matching and (checks := find(run, commands)):
            for check in checks:
                commands[check].via[run.key] = kind
            return checks
    return [own]


def _covered(run: _Run, commands: dict[Check, _Episode]) -> list[Check]:
    return [c for c, e in commands.items() if e.last is not None and run.covers(e.last)]


def _described(run: _Run, commands: dict[Check, _Episode]) -> list[Check]:
    return [
        check
        for check, e in commands.items()
        if e.last is not None and same_intent(e.last.attempt(), run.attempt())
    ][:1]


def _matched(run: _Run, commands: dict[Check, _Episode]) -> list[Check]:
    scored = [
        (found, check)
        for check, episode in commands.items()
        if episode.last is not None
        and (
            found := same_check(episode.last.attempt(), run.attempt(), code_changed=episode.changed)
        )
        is not None
    ]
    return [max(scored)[1]] if scored else []


def _variant_of(run: _Run, commands: dict[Check, _Episode]) -> list[Check]:
    """Return the latest failing command with the run's target: its key but for options."""
    found = [
        (episode.last.at, check)
        for check, episode in commands.items()
        if run.target is not None and episode.last is not None and episode.last.target == run.target
    ]
    return [max(found)[1]] if found else []


def _varied(run: _Run, episode: _Episode) -> bool:
    """Whether a non-test run is the episode's last failure changed: the same target, new setup.

    A run another step joined (stated intent, the learned matcher) with another target
    (`kubectl get svc` after `kubectl get pods`) is another command, not a change.
    """
    last = episode.last
    if last is None or run.is_test:
        return False
    same = run.key == last.key or (run.target is not None and run.target == last.target)
    return same and (run.setup or run.key) != (last.setup or last.key)


def _name_join(episode: _Episode, run: _Run) -> None:
    """Name the episode by the step that joined the run to it, if that step is less reliable."""
    kind = episode.via.get(run.key)
    if kind is not None and _PREFERENCE.index(kind) > _PREFERENCE.index(episode.matched_by):
        episode.matched_by = kind


def _fail(failing: dict[Check, _Episode], check: Check, run: _Run) -> None:
    """Open the check's episode, or count a new attempt if a file changed since its failure."""
    episode = failing.get(check)
    if episode is None:
        failing[check] = episode = _Episode(check[0], check[1], run.at)
    elif episode.changed:
        episode.attempts += 1
        episode.changed = False
    _name_join(episode, run)
    episode.keys.add(run.key)
    episode.failed_runs.add(run.at)
    episode.last = run
    if run.signature:
        episode.signatures.add(run.signature)


def _is_check(key: str) -> bool:
    """Whether a command key runs a program that fails only when something is wrong."""
    parsed = parse_command(key)
    inspects = all(is_inspection(program) for program in parsed.programs)
    return bool(parsed.programs) and not parsed.expected_to_fail and not inspects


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
