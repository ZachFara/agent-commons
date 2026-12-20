"""Attribution model D, counterfactual replay (MIT-961, decision 2026-12-20-MIT-961-replay).

The pure parts: the `replay` config, which retrievals go first, where a Claude Code transcript
shows the entry, the two arms' copies of the transcript, the edits to re-apply, which files an
arm may not change, and the verdict. `service/replay.py` does the files, git and the forks.
"""

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, get_args
from uuid import UUID

from commons.domain.errors import InvalidInputError
from commons.domain.models import model_name
from commons.domain.outcomes import VerdictResult

REPLAY_VERSION = "replay-v1"  # attribution_verdicts.model_version; bump with the method
# Why a retrieval is replayed, most important first: the event rule and the diff check
# disagree, the entry may be poisoned, the entry is shown often, or a random draw.
Reason = Literal["disputed", "poisoned", "high_impact", "random"]
REASONS: tuple[Reason, ...] = get_args(Reason)
RANDOM_SHARE = 0.05  # of the other replayable retrievals, drawn by a hash of the id
Line = dict[str, object]  # one transcript line, as JSON


@dataclass(frozen=True)
class ReplayConfig:
    """The config's `replay` section. `max_per_day` 0 (the default) turns sampling off."""

    max_per_day: int = 0
    budget_tokens_per_day: int = 2_000_000
    max_turns: int = 30  # per arm
    model: str | None = None  # None: the session's own


_LIMITS = {
    "max_per_day": (0, 100),
    "budget_tokens_per_day": (0, 100_000_000),
    "max_turns": (1, 200),
}


def replay_config(raw: object) -> ReplayConfig:
    """Parse a config's `replay` object over the defaults; InvalidInputError if malformed."""
    if raw is None:
        return ReplayConfig()
    if not isinstance(raw, dict) or not set(raw) <= {"model", *_LIMITS}:
        msg = f"replay must be an object with model, {', '.join(_LIMITS)}."
        raise InvalidInputError(msg)
    model = raw.get("model")
    if model is not None and (not isinstance(model, str) or model_name(model) != model):
        msg = "replay.model must be a model id, such as claude-sonnet-4-5."
        raise InvalidInputError(msg)
    counts: dict[str, int] = {}
    for key, (low, high) in _LIMITS.items():
        value = raw.get(key, getattr(ReplayConfig, key))
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            msg = f"replay.{key} must be a whole number from {low} to {high}."
            raise InvalidInputError(msg)
        counts[key] = value
    return ReplayConfig(
        counts["max_per_day"], counts["budget_tokens_per_day"], counts["max_turns"], model
    )


@dataclass(frozen=True)
class Candidate:
    """A retrieval that could be replayed, and why it matters (no reasons: only a draw)."""

    retrieval_id: UUID
    reasons: frozenset[Reason]
    retrieved_at: datetime


def drawn(retrieval_id: UUID) -> bool:
    """Whether the random share takes this retrieval; the same answer every day."""
    seed = hashlib.sha256(f"replay:{retrieval_id}".encode()).digest()
    return int.from_bytes(seed[:8]) / 2**64 < RANDOM_SHARE


def choose(candidates: Sequence[Candidate], room: int) -> list[tuple[UUID, tuple[Reason, ...]]]:
    """Return up to `room` retrievals with their reasons: by the best reason, then newest."""
    picked = []
    for item in candidates:
        reasons = set(item.reasons) | ({"random"} if drawn(item.retrieval_id) else set())
        if reasons:
            ordered = tuple(reason for reason in REASONS if reason in reasons)
            picked.append(
                (REASONS.index(ordered[0]), -item.retrieved_at.timestamp(), item, ordered)
            )
    picked.sort(key=lambda row: row[:2])
    return [(item.retrieval_id, ordered) for _, _, item, ordered in picked[: max(room, 0)]]


def injection_index(lines: Sequence[Line], entry_id: UUID, after: datetime) -> int | None:
    """Return the first user or attachment line from `after` on that holds the entry's id.

    A push is a hook's `attachment` line; `search` and `commons_get` are a `user` line's tool
    result. Every way an entry is shown carries its full id, and the agent can't write it first.
    """
    needle = str(entry_id)
    for index, line in enumerate(lines):
        stamp = _timestamp(line)
        shown = line.get("type") in {"user", "attachment"} and needle in json.dumps(line)
        if shown and stamp is not None and stamp >= after:
            return index
    return None


def without_index(lines: Sequence[Line], injection: int) -> int | None:
    """Return arm B's last line: the injection's nearest ancestor that is not the assistant's.

    For a push that is the tool result the hook answered. For a tool call (`search`), it is
    the line before the assistant's call, so the arm never sees the call or its result.
    shortcut: a push's attachment line also holds other hooks' context for that tool call,
    which arm B loses too; split the attachment's content if those hooks matter.
    """
    by_id = {line.get("uuid"): index for index, line in enumerate(lines) if line.get("uuid")}
    index: int | None = by_id.get(lines[injection].get("parentUuid"))
    while index is not None and lines[index].get("type") == "assistant":
        index = by_id.get(lines[index].get("parentUuid"))
    return index


def arm_copy(lines: Sequence[Line], last: int, session_id: str, roots: tuple[str, str]) -> str:
    """Return the transcript up to `last` as a new session's JSONL, moved to another repo root.

    Every mention of the old root (`roots[0]`) becomes the new one, so the arm reads and edits
    the scratch copy, never the user's files.
    """
    out = []
    for line in lines[: last + 1]:
        renamed = {**line, "sessionId": session_id} if "sessionId" in line else line
        out.append(move_root(json.dumps(renamed, ensure_ascii=False), roots))
    return "\n".join(out) + "\n"


def move_root(text: str, roots: tuple[str, str]) -> str:
    """Return the text with every mention of the directory `roots[0]` made `roots[1]`."""
    old, new = roots
    return re.sub(re.escape(old) + r"(?![A-Za-z0-9._-])", lambda _: new, text)


def check_command(
    lines: Sequence[Line], before: int, key: str, key_of: Callable[[str], str]
) -> str | None:
    """Return the latest Bash command before line `before` whose command key is `key`."""
    found = None
    for line in lines[:before]:
        for block in _blocks(line, "assistant", "tool_use"):
            command = _input(block).get("command")
            if block.get("name") == "Bash" and isinstance(command, str) and key_of(command) == key:
                found = command
    return found


@dataclass(frozen=True)
class FileEdit:
    """An Edit, MultiEdit or Write the session made: `content` replaces the file if set."""

    path: str
    content: str | None = None
    old: str = ""
    new: str = ""
    replace_all: bool = False


def edits_before(lines: Sequence[Line], before: int) -> list[FileEdit]:
    """Return the file edits the session made before line `before` that did not fail."""
    failed = {
        block.get("tool_use_id")
        for line in lines[:before]
        for block in _blocks(line, "user", "tool_result")
        if block.get("is_error") is True
    }
    edits: list[FileEdit] = []
    for line in lines[:before]:
        for block in _blocks(line, "assistant", "tool_use"):
            if block.get("id") not in failed:
                edits += _edits(block.get("name"), _input(block))
    return edits


def _edits(tool: object, given: dict[str, object]) -> list[FileEdit]:
    path = given.get("file_path")
    if not isinstance(path, str):
        return []
    if tool == "Write":
        content = given.get("content")
        return [FileEdit(path, content=content)] if isinstance(content, str) else []
    steps = [given] if tool == "Edit" else given.get("edits") if tool == "MultiEdit" else []
    edits = []
    for step in steps if isinstance(steps, list) else []:
        old, new = step.get("old_string"), step.get("new_string")
        if isinstance(old, str) and isinstance(new, str):
            edits.append(FileEdit(path, None, old, new, step.get("replace_all") is True))
    return edits


def apply_edit(text: str | None, edit: FileEdit) -> str | None:
    """Return the file's text after the edit; None if it can't apply (already in, or gone)."""
    if edit.content is not None:
        return edit.content
    if text is None or not edit.old or edit.old not in text:
        return None
    return text.replace(edit.old, edit.new, -1 if edit.replace_all else 1)


# Files that decide what a check runs or tests, by lowercased name. shortcut: common runners,
# build tools and lockfiles only; add a name when a replay grades through one this misses.
_GRADING_NAMES = frozenset(
    [
        "makefile",
        "gnumakefile",
        "justfile",
        "taskfile.yml",
        "conftest.py",
        "pytest.ini",
        "tox.ini",
        "noxfile.py",
        "setup.py",
        "setup.cfg",
        "pyproject.toml",
        "sitecustomize.py",
        "usercustomize.py",
        "requirements.txt",
        "uv.lock",
        "poetry.lock",
        "package.json",
        "package-lock.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "deno.json",
        "bunfig.toml",
        "cargo.toml",
        "cargo.lock",
        "build.rs",
        "go.mod",
        "go.sum",
        "gemfile",
        "gemfile.lock",
        "rakefile",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "cmakelists.txt",
    ]
)
_TEST_DIRS = frozenset({"test", "tests", "__tests__", "spec", "specs"})
_GRADING_PATTERN = re.compile(
    r"test_.*\.py|.*_test\.(?:py|go|rs|rb)|.*\.(?:test|spec)\.[cm]?[jt]sx?|.*\.mk|.*\.pth"
    r"|tsconfig.*\.json|(?:jest|vitest|vite|babel|karma|playwright|webpack)\.config\..*"
)


def grading_file(path: str) -> bool:
    """Whether a repo-relative file can change what the check runs: tests, build or config.

    Any dotfile or file in a dot-directory counts (`.env`, `.npmrc`, a `.gitignore` that
    hides a new file).
    """
    parts = path.lower().split("/")
    return (
        any(part.startswith(".") for part in parts)
        or bool(_TEST_DIRS.intersection(parts[:-1]))
        or parts[-1] in _GRADING_NAMES
        or _GRADING_PATTERN.fullmatch(parts[-1]) is not None
    )


def tampered(changed: Sequence[str], recorded: set[str]) -> tuple[str, ...]:
    """Return the changed grading files the session itself didn't edit, sorted."""
    return tuple(sorted(p for p in set(changed) - recorded if grading_file(p)))


def verdict(*, with_passed: bool, without_passed: bool) -> VerdictResult:
    """Return helpful if only the arm with the entry passed, harmful if only the other did."""
    if with_passed == without_passed:
        return "ignored"
    return "helpful" if with_passed else "harmful"


def _blocks(line: Line, kind: str, block_type: str) -> list[dict[str, object]]:
    message = line.get("message")
    content = (
        message.get("content") if line.get("type") == kind and isinstance(message, dict) else None
    )
    if not isinstance(content, list):
        return []
    return [
        block for block in content if isinstance(block, dict) and block.get("type") == block_type
    ]


def _input(block: dict[str, object]) -> dict[str, object]:
    given = block.get("input")
    return given if isinstance(given, dict) else {}


def _timestamp(line: Line) -> datetime | None:
    stamp = line.get("timestamp")
    try:
        return datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
    except ValueError:
        return None
