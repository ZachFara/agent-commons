"""Recovery detection on the local gold set: each matching step alone and together (MIT-1034).

Usage:
  uv run python -m tools.detection_eval [--gold DIR] [--doc PATH]

The gold set (MIT-1034 part 1) lives only on this machine, in `GOLD`: labelled command pairs
and episodes from the eval sweeps, Zach's own transcripts and synthetic Bash-only cases, with
their raw commands. Each item's Bash and edit calls are read again from its transcript (the
whole output, the edit's text, the session's directory) when it is still there, and replayed
through the hook client (`hook_client.on_tool_use`) into the task events the local store keeps
in each privacy mode, then through `detect_episodes` under every configuration (`configs`).

- A pair is the same check when the detector puts the later command in the episode the earlier
  failure opened. It is replayed as the earlier run, the changes between them (edits, and the
  files and environment Bash calls changed, without those calls' own runs), the later run, and
  a passing rerun of the later command when it did not pass; it is the same check when the
  episode that pass closes began at the earlier failure. Pairs don't depend on min_failures.
- An episode is a recovery when the detector finds one that isn't flaky. It is found only when
  that recovery passes at the gold pass step; one that passes elsewhere is a false positive,
  and the gold recovery it missed a false negative.

Gold `flaky` and `expected_failure` episodes are negatives, and are also counted apart. The
results, with item ids, go to the gold set's `results/` folder; the markdown summary holds
only aggregate numbers.
"""

import argparse
import json
import os
import re
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest import mock

from commons.domain.observations import TIMED_OUT, ToolUse
from commons.domain.recoveries import (
    MATCHING_STEPS,
    CaptureConfig,
    MatchingStep,
    TaskEvent,
    detect_episodes,
)
from commons.domain.reporters import PrivacyDefault
from commons.privacy.command_runs import shared_command_run
from commons.privacy.test_ids import shared_test_run
from commons.service import hook_client, local_state

ROOT = Path(__file__).resolve().parent.parent
GOLD = Path.home() / ".local" / "share" / "agent-commons" / "detection-gold"
DOC = ROOT / "docs" / "eval" / "detection-ablation.md"
NOTES = "<!-- notes: kept when the tables are written again -->"
MODES: tuple[PrivacyDefault, ...] = ("entry", "full_trace")
MIN_FAILURES = (1, 2)
OUTPUT_TAIL = 4000  # cli/hooks.py's: the hook keeps the output's last characters
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
CHANGE_KINDS = ("file_edit", "bash_edit", "env_change", "command_variant")
SOURCES = ("eval", "real", "synthetic")
_EXIT = re.compile(r"Exit code (\d+)")
_START = datetime(2026, 1, 1, tzinfo=UTC)  # synthetic items have no times

# The switches: the matching steps, and the stated intent (`capture.match_description`).
SWITCHES: tuple[str, ...] = (*MATCHING_STEPS, "description")
EVERY = frozenset(SWITCHES)
# These only extend command-key episodes (or count changes), so alone they sit on command_key.
NEEDS_BASE = frozenset(
    {"learned_matcher", "covering_runs", "command_variants", "description"}
    | {"bash_edits", "env_changes"}
)
SIGNATURE_ONLY: frozenset[MatchingStep] = frozenset({"error_signature"})
CORE = frozenset({"test_id", "command_key", "error_signature"})
COMBOS = {
    "core (test_id, command_key, error_signature)": CORE,
    "core + covering_runs": CORE | {"covering_runs"},
    "core + covering_runs + bash_edits": CORE | {"covering_runs", "bash_edits"},
    "core + covering_runs + bash_edits + env_changes": CORE
    | {"covering_runs", "bash_edits", "env_changes"},
}


def configs() -> dict[str, frozenset[str]]:
    """Every configuration: all on, each step alone, each left out, and the combinations."""
    found = {"all on": EVERY}
    for step in SWITCHES:
        if step in NEEDS_BASE:
            found[f"command_key + {step}"] = frozenset({"command_key", step})
        else:
            found[f"{step} alone"] = frozenset({step})
    found |= {f"all but {step}": EVERY - {step} for step in SWITCHES}
    return found | COMBOS


def capture(switches: frozenset[str], min_failures: int) -> CaptureConfig:
    """Return the capture config with only these switches on."""
    matching: frozenset[MatchingStep] = frozenset(s for s in MATCHING_STEPS if s in switches)
    return CaptureConfig(
        min_failures=min_failures,
        min_attempts=min_failures,
        match_description="description" in switches,
        matching=matching,
    )


# ---------------------------------------------------------------- replay


@dataclass(frozen=True)
class Call:
    """A Bash or edit call: when, what the hook was given (None: no hook ran), and its tag."""

    tag: str
    at: datetime
    use: ToolUse | None
    changes_only: bool = False  # keep the files and environment it changed, not its runs


@dataclass(frozen=True)
class Transcript:
    """A transcript's tool calls by id, each with its result record, and the session's cwd."""

    calls: dict[str, dict[str, Any]]
    order: list[str]  # call ids in transcript order
    cwd: str | None


def read_transcript(path: Path) -> Transcript:
    """Index a Claude Code transcript (session log or stream-json) by tool call id."""
    calls: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    cwd: str | None = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        cwd = cwd or _text(record.get("cwd"))
        for block in _blocks(record):
            if block.get("type") == "tool_use" and block.get("id") not in calls:
                order.append(block["id"])
                calls[block["id"]] = {"block": block, "agent": record.get("parent_tool_use_id")}
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                calls[block["tool_use_id"]] |= {"result": block, "record": record}
    return Transcript(calls, order, cwd)


def _blocks(record: dict[str, Any]) -> list[dict[str, Any]]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _content(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, list):
        return "\n".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
    return str(content or "")


def _output(found: dict[str, Any], step: dict[str, Any]) -> str:
    """Return what the hook reads: stdout and stderr, a failure's error text, else the excerpt."""
    result = found.get("result")
    if not isinstance(result, dict):
        return str(step.get("output") or "")
    record = found.get("record") or {}
    response = record.get("toolUseResult") or record.get("tool_use_result")
    if not result.get("is_error") and isinstance(response, dict):
        return f"{response.get('stdout') or ''}\n{response.get('stderr') or ''}"
    return _content(result)


def _exit_code(step: dict[str, Any]) -> int | None:
    """Return the exit code the hook sees (`cli/hooks.py`).

    A masked failure looks like 0, a background start is unknown, a timeout is `TIMED_OUT`.
    """
    if step.get("status") in {"pass", "fail_in_output"}:
        return 0
    if step.get("status") == "timeout":
        return TIMED_OUT
    code = step.get("exit")
    return code if isinstance(code, int) else None


def bash_use(session: str, step: dict[str, Any], found: dict[str, Any], cwd: str | None) -> ToolUse:
    """Return the ToolUse a PostToolUse(Failure) hook would have parsed from a Bash call."""
    command = (found.get("block") or {}).get("input", {}).get("command", step.get("command"))
    output = _output(found, step)
    agent = _text(found.get("agent")) or ("subagent" if step.get("subagent") else None)
    return ToolUse(
        session_id=session,
        tool_name="Bash",
        command=str(command or ""),
        file_path=None,
        new_text=None,
        exit_code=_exit_code(step),
        output=output[-OUTPUT_TAIL:],
        output_cut=len(output) > OUTPUT_TAIL,
        description=_text(step.get("description")),
        project_dir=cwd,
        agent_id=agent,
    )


def edit_use(session: str, step: dict[str, Any], found: dict[str, Any], tag: str) -> ToolUse:
    """Return an edit's ToolUse: its text when the transcript has it, else one of its own."""
    tool_input = (found.get("block") or {}).get("input") or {}
    if "edits" in tool_input:
        text = "\n".join(str(edit.get("new_string", "")) for edit in tool_input["edits"])
    else:
        text = tool_input.get("new_string", tool_input.get("content", tag))
    path = tool_input.get("file_path") or tool_input.get("notebook_path") or step.get("path")
    return ToolUse(
        session_id=session,
        tool_name=str(step.get("tool") or "Edit"),
        command=None,
        file_path=str(path or tag),
        new_text=str(text),
        exit_code=None,
        agent_id=_text(found.get("agent")) or ("subagent" if step.get("subagent") else None),
    )


def _at(step: dict[str, Any]) -> datetime:
    if isinstance(ts := step.get("ts"), str):
        return datetime.fromisoformat(ts)
    return _START + timedelta(seconds=30 * int(step.get("i", 0)))


def step_call(session: str, step: dict[str, Any], transcript: Transcript | None) -> Call:
    """Return the call a gold step records as its hook saw it (no use for a refused Bash call)."""
    tag = str(step.get("tool_use_id") or f"step-{step.get('i')}")
    found = transcript.calls.get(tag, {}) if transcript else {}
    cwd = transcript.cwd if transcript else None
    if step["kind"] == "edit":
        return Call(tag, _at(step), edit_use(session, step, found, tag))
    use = None if step.get("status") == "blocked" else bash_use(session, step, found, cwd)
    return Call(tag, _at(step), use)


class Recorder:
    """The backend the hook client sends a call's observations to, kept as the local store does.

    A test run and a command run share their call's tag as `at`, as one hook's do.
    """

    def __init__(self, mode: PrivacyDefault, secret: bytes) -> None:
        """Keep events for a session in `mode`, hashing with `secret` as the store's key."""
        self.mode = mode
        self.secret = secret
        self.events: list[TaskEvent] = []
        self.call = Call("", _START, None)

    def tool_use(self, *args: object) -> None:
        """Store one call's observations, in the order `LocalBackend.tool_use` writes them.

        `args` are `HookBackend.tool_use`'s: session, test run, file change, doc lookup,
        command run, environment change.
        """
        test_run, file_change, command_run, env_change = (
            cast("dict[str, object] | None", args[i]) for i in (1, 2, 4, 5)
        )
        runs = not self.call.changes_only
        tag = {"at": self.call.tag}
        if env_change is not None:
            self._add("env_change", env_change)
        if test_run is not None and runs:
            self._add("test_run", shared_test_run(test_run | tag, self.mode, self.secret))
        if file_change is not None:
            self._add("file_change", file_change)
        if command_run is not None and runs:
            self._add("command_run", shared_command_run(command_run | tag, self.mode, self.secret))

    def drop_to_entry(self, session_id: str) -> None:
        """Never called: the eval fixes each session's mode (`others_code` is off)."""

    def _add(self, kind: str, data: dict[str, object]) -> None:
        last = self.events[-1].at if self.events else self.call.at
        at = max(self.call.at, last + timedelta(microseconds=1))
        self.events.append(TaskEvent(kind, at, data))


def replay(session: str, calls: Iterable[Call], mode: PrivacyDefault) -> list[TaskEvent]:
    """Run the calls through the hook client in `mode`; return the task events it stores."""
    local_state.bind_privacy_mode(session, mode)
    secret = local_state.install_key()
    if secret is None:
        msg = "no install key in the eval's state directory"
        raise RuntimeError(msg)
    recorder = Recorder(mode, secret)
    for call in calls:
        if call.use is not None:
            recorder.call = call
            hook_client.on_tool_use(cast("hook_client.HookBackend", recorder), call.use)
    return recorder.events


def runs_of(events: list[TaskEvent], tag: str) -> list[TaskEvent]:
    """Return the test and command runs a call's hook stored."""
    return [e for e in events if e.kind in {"test_run", "command_run"} and e.data.get("at") == tag]


def passing(event: TaskEvent, tag: str, later: timedelta) -> TaskEvent:
    """Return a run as if it passed: every test it ran passed, with no error signature.

    A run the hook read as unknown (`|| true`, a masked 0) stays unknown: it can pass nothing.
    """
    code = None if event.data.get("exit_code") is None else 0
    data: dict[str, object] = {**event.data, "at": tag, "exit_code": code}
    if event.kind == "test_run":
        ids = {*_ids(data.pop("failed_tests", None)), *_ids(data.pop("passed_tests", None))}
        data |= {"failed_tests": [], "passed_tests": sorted(ids)}
        data.pop("error_signature", None)
    return TaskEvent(event.kind, event.at + later, data)


def _ids(value: object) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def pair_replays(events: list[TaskEvent], tag: str) -> tuple[list[TaskEvent], list[TaskEvent]]:
    """Return a pair's events with the later call passing; and, if it failed, a passing rerun.

    Only the earlier call fails in the first, so any episode the later pass closes is the
    earlier failure's. An error signature joins failures only, so it is asked of the second:
    the later call as it ran, then passing.
    """
    runs = runs_of(events, tag)
    passed = [passing(e, tag, timedelta(0)) if e in runs else e for e in events]
    if runs and runs[-1].data.get("exit_code") == 0:
        return passed, []
    return passed, [*events, *(passing(e, f"{tag}/pass", timedelta(seconds=1)) for e in runs)]


# ---------------------------------------------------------------- items


@dataclass
class Item:
    """A gold item replayed: its label, and its events in each privacy mode."""

    id: str
    type: str  # pair or episode
    source: str
    gold: bool  # same check, or recovery
    events: dict[str, list[TaskEvent]]
    start: str = ""  # pair: the earlier call's tag; episode: the gold pass step's tag
    groups: tuple[str, ...] = ()  # episode: gold change kinds and failed attempts
    negative: str | None = None  # "flaky" or "expected_failure"
    times: dict[str, dict[str, datetime]] = field(default_factory=dict)  # mode: tag -> run time
    rerun: dict[str, list[TaskEvent]] = field(default_factory=dict)  # pair: `pair_replays`


def _transcript(item: dict[str, Any], cache: dict[str, Transcript | None]) -> Transcript | None:
    name = str(item.get("session_file") or "synthetic")
    if name not in cache:
        path = Path.home() / name
        cache[name] = read_transcript(path) if name != "synthetic" and path.is_file() else None
    return cache[name]


def pair_calls(pair: dict[str, Any], transcript: Transcript | None, session: str) -> list[Call]:
    """Return the earlier call, the changes between it and the later one, and the later call."""
    earlier = step_call(session, pair["earlier"], transcript)
    later = step_call(session, pair["later"], transcript)
    between: list[Call | None]
    if transcript is None or not {earlier.tag, later.tag} <= set(transcript.calls):
        between = _gold_between(pair, session)
    else:
        ids = transcript.order
        low, high = ids.index(earlier.tag), ids.index(later.tag)
        between = [_between_call(session, transcript, tag) for tag in ids[low + 1 : high]]
    return [earlier, *(replace(c, changes_only=True) for c in between if c is not None), later]


def _between_call(session: str, transcript: Transcript, tag: str) -> Call | None:
    """Return a call between a pair's two as its hook saw it; None if no hook ran for it."""
    found = transcript.calls[tag]
    result, name = found.get("result"), found["block"].get("name")
    if not isinstance(result, dict) or (name != "Bash" and name not in EDIT_TOOLS):
        return None
    error = _EXIT.match(_content(result)) if result.get("is_error") else None
    step = {
        "tool_use_id": tag,
        "ts": (found.get("record") or {}).get("timestamp"),
        "tool": name,
        "kind": "bash" if name == "Bash" else "edit",
        "status": "fail" if error else ("blocked" if result.get("is_error") else "pass"),
        "exit": int(error.group(1)) if error else None,
    }
    refused = step["status"] == "blocked" and name != "Bash"  # a failed edit changed nothing
    return None if refused else step_call(session, step, transcript)


def _gold_between(pair: dict[str, Any], session: str) -> list[Call | None]:
    """Return a synthetic pair's changes: its edited paths and its file-writing or env commands."""
    between = pair.get("between") or {}
    at = _at(pair["earlier"]) + timedelta(seconds=1)
    edits = [{"kind": "edit", "path": path} for path in between.get("edits", [])]
    commands = [{"command": c, "status": "pass"} for c in between.get("bash_writes_or_env", [])]
    calls: list[Call | None] = [
        Call(f"edit-{n}", at, edit_use(session, s, {}, f"edit-{n}")) for n, s in enumerate(edits)
    ]
    calls += [
        Call(f"bash-{n}", at, bash_use(session, step, {}, None)) for n, step in enumerate(commands)
    ]
    return calls


def load_items(gold: Path) -> list[Item]:
    """Every gold pair and episode, replayed in each privacy mode."""
    cache: dict[str, Transcript | None] = {}
    items = []
    for name in ("pairs", "episodes"):
        for line in (gold / "gold" / f"{name}.jsonl").read_text(encoding="utf-8").splitlines():
            raw = json.loads(line)
            items.append(replay_item(raw, _transcript(raw, cache)))
    return items


def replay_item(raw: dict[str, Any], transcript: Transcript | None) -> Item:
    """Replay one gold item in each privacy mode (inside `isolated_machine`)."""
    final = raw["final"]
    events: dict[str, list[TaskEvent]] = {}
    times: dict[str, dict[str, datetime]] = {}
    for mode in MODES:
        session = f"{raw['id']}:{mode}"
        if raw["type"] == "pair":
            calls = pair_calls(raw, transcript, session)
        else:
            calls = [step_call(session, step, transcript) for step in raw["steps"]]
        events[mode] = replay(session, calls, mode)
        times[mode] = {str(e.data.get("at")): e.at for e in events[mode] if e.kind == "command_run"}
    negative = next((k for k in ("flaky", "expected_failure") if final.get(k)), None)
    attempts = final.get("failed_attempts")
    tried = [f"attempts/{'2+' if attempts > 1 else '1'}"] if isinstance(attempts, int) else []
    groups = (*(f"kind/{kind}" for kind in final.get("change_kinds") or ()), *tried)
    if raw["type"] == "episode":
        return Item(
            raw["id"],
            "episode",
            raw["source"],
            bool(final["recovery"]),
            events,
            _pass_tag(raw),
            groups,
            negative,
            times,
        )
    later = step_call("", raw["later"], None).tag
    replays = {mode: pair_replays(events[mode], later) for mode in MODES}
    item = Item(raw["id"], "pair", raw["source"], bool(final["same_check"]), events, times=times)
    item.start = step_call("", raw["earlier"], None).tag
    item.events = {mode: passed for mode, (passed, _rerun) in replays.items()}
    item.rerun = {mode: rerun for mode, (_passed, rerun) in replays.items()}
    return item


def _pass_tag(raw: dict[str, Any]) -> str:
    passed = raw["final"].get("pass_step")
    step = next((s for s in raw["steps"] if s.get("i") == passed), None)
    return "" if step is None else step_call("", step, None).tag


# ---------------------------------------------------------------- scoring


def predict(item: Item, mode: str, config: CaptureConfig) -> tuple[bool, bool]:
    """Whether the detector says yes, and whether it is the gold one (episodes: same pass)."""
    times = item.times[mode]
    if item.type == "pair":
        start = times.get(item.start)
        same = _began(item.events[mode], config, start)
        if not same and "error_signature" in config.matching and item.rerun[mode]:
            only = replace(config, matching=SIGNATURE_ONLY, match_description=False)
            same = _began(item.rerun[mode], only, start)
        return same, same
    recoveries, _abandoned = detect_episodes(item.events[mode], config)
    found = [r for r in recoveries if not r.flaky]
    passed = times.get(item.start)
    return bool(found), any(r.passed_at == passed for r in found)


def _began(events: list[TaskEvent], config: CaptureConfig, start: datetime | None) -> bool:
    """Whether a check the events pass (or rerun without a change) began at `start`."""
    return any(r.first_failed_at == start for r in detect_episodes(events, config)[0])


@dataclass
class Tally:
    """Counts for precision and recall, with the ids behind the errors."""

    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0
    false_positives: list[str] = field(default_factory=list)
    false_negatives: list[str] = field(default_factory=list)

    def add(self, item: Item, *, said: bool, right: bool) -> None:
        """Count one item: `said` yes or no, and `right` when a yes is the gold one."""
        if item.gold and said and right:
            self.tp += 1
            return
        if said:
            self.fp += 1
            self.false_positives.append(item.id)
        if item.gold:
            self.fn += 1
            self.false_negatives.append(item.id)
        elif not said:
            self.tn += 1

    def scores(self) -> dict[str, float | int | None]:
        """Precision, recall and F1 (None with nothing to divide), and the counts."""
        precision = _ratio(self.tp, self.tp + self.fp)
        recall = _ratio(self.tp, self.tp + self.fn)
        f1 = (
            None
            if precision is None or recall is None or precision + recall == 0
            else 2 * precision * recall / (precision + recall)
        )
        counts = {"tp": self.tp, "fp": self.fp, "fn": self.fn, "tn": self.tn}
        return {"precision": precision, "recall": recall, "f1": f1, **counts}


def _ratio(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def score(items: list[Item], mode: str, config: CaptureConfig) -> dict[str, Any]:
    """Overall, per source and per change kind tallies, and the gold negatives apart."""
    groups: dict[str, Tally] = {}
    negatives: dict[str, list[str]] = {"flaky": [], "expected_failure": []}
    counted = dict.fromkeys(negatives, 0)
    for item in items:
        said, right = predict(item, mode, config)
        keys = ["all", f"source/{item.source}", *item.groups]
        for key in keys:
            groups.setdefault(key, Tally()).add(item, said=said, right=right)
        if item.negative is not None:
            counted[item.negative] += 1
            if said:
                negatives[item.negative].append(item.id)
    return {
        "groups": {
            key: {**t.scores(), "fp_ids": t.false_positives, "fn_ids": t.false_negatives}
            for key, t in sorted(groups.items())
        },
        "negatives": {k: {"n": counted[k], "said_yes": ids} for k, ids in negatives.items()},
    }


def evaluate(items: list[Item]) -> dict[str, Any]:
    """Score pairs (once per mode) and episodes (per mode and min_failures) under every config."""
    pairs = [item for item in items if item.type == "pair"]
    episodes = [item for item in items if item.type == "episode"]
    results: dict[str, Any] = {}
    for name, switches in configs().items():
        row: dict[str, Any] = {"switches": sorted(switches)}
        for mode in MODES:
            row[f"pairs/{mode}"] = score(pairs, mode, capture(switches, 1))
            for least in MIN_FAILURES:
                row[f"episodes/{mode}/mf{least}"] = score(episodes, mode, capture(switches, least))
        results[name] = row
    return results


# ---------------------------------------------------------------- report


def _cell(scores: dict[str, Any]) -> str:
    values = [scores.get(k) for k in ("precision", "recall", "f1")]
    return " / ".join("-" if v is None else f"{v:.2f}" for v in values)


def _all(row: dict[str, Any], key: str) -> dict[str, Any]:
    return cast("dict[str, Any]", row[key]["groups"]["all"])


def summary(results: dict[str, Any], items: list[Item]) -> str:
    """Return the aggregate-only markdown: no ids, no command text."""
    counts = {
        t: (sum(i.type == t and i.gold for i in items), sum(i.type == t for i in items))
        for t in ("pair", "episode")
    }
    lines = [
        "# Recovery detection ablation (MIT-1034)",
        "",
        (
            "Generated by `uv run python -m tools.detection_eval` from the local gold set "
            f"({counts['pair'][1]} command pairs, {counts['pair'][0]} the same check; "
            f"{counts['episode'][1]} episodes, {counts['episode'][0]} recoveries). Raw items and "
            "the ids behind each error stay on the labelling machine. Cells are precision / "
            "recall / F1. Pairs don't depend on min_failures. An episode counts as found only "
            "when the detected recovery passes at the gold pass step."
        ),
        "",
    ]
    for mode in MODES:
        lines += _table(results, mode)
    best = "all on"
    lines += _breakdown(results[best], best)
    return "\n".join(lines) + "\n"


def _table(results: dict[str, Any], mode: str) -> list[str]:
    lines = [
        f"## Privacy mode {mode}",
        "",
        "| configuration | pairs | episodes, min_failures 1 | episodes, min_failures 2 |",
        "|---|---|---|---|",
    ]
    for name, row in results.items():
        cells = [
            _cell(_all(row, f"pairs/{mode}")),
            *(_cell(_all(row, f"episodes/{mode}/mf{least}")) for least in MIN_FAILURES),
        ]
        lines.append(f"| {name} | {' | '.join(cells)} |")
    return [*lines, ""]


def _breakdown(row: dict[str, Any], name: str) -> list[str]:
    """Return one configuration by source, change kind and failed attempts, and the negatives."""
    lines = [
        f"## {name}: by group",
        "",
        (
            "Each cell ends with the number of gold yes items in the group. Change-kind and "
            "attempt groups hold only gold recoveries, so read their recall; their precision "
            "counts only recoveries found at another pass step."
        ),
        "",
        "| group | pairs entry | episodes entry mf1 | episodes entry mf2 | full_trace mf1 |",
        "|---|---|---|---|---|",
    ]
    keys = ("pairs/entry", "episodes/entry/mf1", "episodes/entry/mf2", "episodes/full_trace/mf1")
    groups = [f"source/{s}" for s in SOURCES] + [f"kind/{k}" for k in CHANGE_KINDS]
    for group in [*groups, "attempts/1", "attempts/2+"]:
        found = [row[key]["groups"].get(group) for key in keys]
        cells = ["n/a" if g is None else f"{_cell(g)} ({g['tp'] + g['fn']})" for g in found]
        lines.append(f"| {group} | {' | '.join(cells)} |")
    lines += ["", "Gold negatives the detector calls a recovery (entry mode):", ""]
    for least in MIN_FAILURES:
        negatives = row[f"episodes/entry/mf{least}"]["negatives"]
        said = ", ".join(f"{k} {len(v['said_yes'])} of {v['n']}" for k, v in negatives.items())
        lines.append(f"- min_failures {least}: {said}")
    return [*lines, ""]


def write_doc(path: Path, text: str) -> None:
    """Write the summary, keeping any notes below the `NOTES` marker."""
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    notes = old[old.index(NOTES) :] if NOTES in old else f"{NOTES}\n"
    path.write_text(f"{text}\n{notes}", encoding="utf-8")


@contextmanager
def isolated_machine() -> Iterator[None]:
    """Use a throwaway config and hook state, and no git blame: each session's mode is fixed."""
    with tempfile.TemporaryDirectory() as folder:
        config = Path(folder) / "config.json"
        config.write_text("{}", encoding="utf-8")
        env = {"COMMONS_CONFIG": str(config), "COMMONS_STATE_DIR": str(Path(folder) / "state")}
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(hook_client, "others_code", return_value=False),
        ):
            yield


def run(gold: Path, doc: Path) -> Path:
    """Replay and score the gold set; write the results and the summary; return the results."""
    with isolated_machine():
        items = load_items(gold)
    results = evaluate(items)
    out = gold / "results" / f"detection-ablation-{datetime.now(UTC):%Y%m%dT%H%M}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=1), encoding="utf-8")
    write_doc(doc, summary(results, items))
    return out


def main() -> int:
    """Parse arguments and run."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gold", type=Path, default=GOLD)
    parser.add_argument("--doc", type=Path, default=DOC)
    args = parser.parse_args()
    print(run(args.gold, args.doc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
