"""Replay recorded sessions through the push paths, offline: what each would have injected.

Push paths are deterministic (MIT-950), so a session's prompts, commands, edits and failures
can be run through `decide_injection` again against any store: no agent runs. Use it to tune
the paths' thresholds (an `injection` object, as in the config) before turning a path on.

Usage:
  COMMONS_DATABASE_URL=<snapshot> uv run python tools/replay_injections.py FILE ...
                                                     [--config injection.json]

FILE is a Claude Code transcript (~/.claude/projects/<project>/<session>.jsonl) or a Commons
session spool (<state dir>/sessions/<hash>.jsonl). A spool holds commands and edits but no
output, so only its install and edit cues match like the live hooks would; its failure cue
is the command alone. The store's own task events hold hashed keys, not text, so they can't
be replayed. Each file replays as one session in a transaction that is rolled back, so
nothing is logged; the task id is derived from the file name, so the holdout draws the same
way on every replay. Point COMMONS_DATABASE_URL at a restored snapshot (scripts/restore.sh),
never at the live store.
"""

import argparse
import json
import sys
import uuid
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from commons.domain.injection import PUSH_PATHS, Cue, InjectionConfig, PushPath, injection_config
from commons.domain.observations import is_install_command, is_test_command, observed_exit_code
from commons.domain.search import CHARS_PER_TOKEN
from commons.service.identity import configured_injection
from commons.service.injection import decide_injection
from commons.store.connection import Connection, connect

EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})
# shortcut: cues are derived here until the push path tickets ship their own cue builders;
# switch to those when they land. session_index, stop and compaction need their builders.
REPLAYED: tuple[PushPath, ...] = ("failure", "test_output", "install", "edit", "prompt")


@dataclass(frozen=True)
class Moment:
    """A point in a recorded session where a push path would look for entries."""

    cue: Cue
    link: str  # file:line of the transcript or spool record


@dataclass(frozen=True)
class Fired:
    """One moment where a path would have injected entries."""

    link: str
    entry_ids: tuple[uuid.UUID, ...]
    tokens: int


def moments(path: Path) -> list[Moment]:
    """Return every cue in a transcript or spool, in order; unreadable lines are skipped."""
    found: list[Moment] = []
    tools: dict[str, dict[str, Any]] = {}  # a transcript's tool calls by id, for their results
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        link = f"{path}:{number}"
        cues = _spool_cues(record) if "type" not in record else _transcript_cues(record, tools)
        found += [Moment(cue, link) for cue in cues]
    return found


def _spool_cues(record: dict[str, Any]) -> list[Cue]:
    command, edited = record.get("command"), record.get("path")
    if isinstance(command, str):
        installs = [Cue("install", command)] if is_install_command(command) else []
        return installs + _ran_cues(command, record.get("exit_code"), "")
    # An edit that replaces text spools a "text" and a "removed" record; the edit fires once.
    return [Cue("edit", edited)] if isinstance(edited, str) and "text" in record else []


def _transcript_cues(record: dict[str, Any], tools: dict[str, dict[str, Any]]) -> list[Cue]:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    # Skill bodies, image notes and compaction summaries never reach UserPromptSubmit.
    typed = record.get("type") == "user" and not record.get("isMeta")
    typed = typed and not record.get("isCompactSummary")
    if isinstance(content, str):
        return [Cue("prompt", content)] if typed and _is_typed(content) else []
    if not isinstance(content, list):
        return []
    cues: list[Cue] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            tools[str(block.get("id"))] = block
            cues += _call_cues(block)
        elif block.get("type") == "tool_result":
            cues += _result_cues(block, tools.get(str(block.get("tool_use_id")), {}))
        elif block.get("type") == "text" and typed and _is_typed(str(block.get("text", ""))):
            cues.append(Cue("prompt", str(block.get("text", ""))))
    return cues


# User-role text the harness writes itself; UserPromptSubmit never sees it.
HARNESS_TEXT = (
    "<local-command-",
    "<bash-stdout>",
    "<bash-stderr>",
    "<task-notification>",
    "[Request interrupted by user",
)


def _is_typed(text: str) -> bool:
    return not text.lstrip().startswith(HARNESS_TEXT)


def _call_cues(call: dict[str, Any]) -> list[Cue]:
    """Cues a tool call gives before it runs: an install, or an edit to a file."""
    arguments = call.get("input") or {}
    command, file_path = arguments.get("command"), arguments.get("file_path")
    if call.get("name") == "Bash" and isinstance(command, str) and is_install_command(command):
        return [Cue("install", command)]
    if call.get("name") in EDIT_TOOLS and isinstance(file_path, str):
        return [Cue("edit", file_path)]
    return []


def _result_cues(result: dict[str, Any], call: dict[str, Any]) -> list[Cue]:
    """Cues a Bash result gives after it ran: a failure, or failing test output."""
    command = (call.get("input") or {}).get("command")
    if call.get("name") != "Bash" or not isinstance(command, str):
        return []
    output = result.get("content")
    if isinstance(output, list):
        output = "\n".join(str(part.get("text", "")) for part in output if isinstance(part, dict))
    return _ran_cues(command, 1 if result.get("is_error") else 0, str(output or ""))


def _ran_cues(command: str, exit_code: object, output: str) -> list[Cue]:
    """Return a failed command's output, or a test run's whose summary failed under a 0."""
    if isinstance(exit_code, int) and exit_code != 0:
        return [Cue("failure", output or command)]
    if is_test_command(command) and observed_exit_code(command, 0, output):
        return [Cue("test_output", output)]
    return []


def replay(conn: Connection, files: list[Path], config: InjectionConfig) -> dict[str, list[Fired]]:
    """Run each file's moments through the push paths; return where each path would fire."""
    fired: dict[str, list[Fired]] = defaultdict(list)
    for path in files:
        task_id = uuid.uuid5(uuid.NAMESPACE_URL, path.name)
        with conn.transaction(force_rollback=True):
            for moment in moments(path):
                shown = decide_injection(conn, task_id, moment.cue, config)
                if shown is not None:
                    tokens = round(len(shown.text) / CHARS_PER_TOKEN)
                    fired[moment.cue.path].append(Fired(moment.link, shown.entry_ids, tokens))
    return fired


def report(fired: dict[str, list[Fired]]) -> str:
    """Per path: would-fire count, entries and tokens, then each moment it fired at."""
    lines = []
    for path in PUSH_PATHS:
        if path not in REPLAYED:
            lines.append(f"{path}: not replayed (needs its path's cue builder)")
            continue
        found = fired.get(path, [])
        entries = sum(len(each.entry_ids) for each in found)
        tokens = sum(each.tokens for each in found)
        lines.append(f"{path}: would fire {len(found)} times, {entries} entries, {tokens} tokens")
        lines += [
            f"  {each.link}  {' '.join(str(e)[:8] for e in each.entry_ids)}  ({each.tokens} tokens)"
            for each in found
        ]
    return "\n".join(lines)


def main() -> int:
    """Replay the files given on the command line and print the per-path report."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("files", nargs="+", type=Path, help="Transcripts or spools (.jsonl).")
    parser.add_argument("--config", type=Path, help="A JSON `injection` object to replay with.")
    args = parser.parse_args()
    config = (
        injection_config(json.loads(args.config.read_text(encoding="utf-8")))
        if args.config
        else configured_injection()
    )
    with connect() as conn:
        print(report(replay(conn, args.files, config)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
