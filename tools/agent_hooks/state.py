"""Local state the agent hooks share: the Cairn issues agents may write to.

Two lists live in `.agents/` in the main checkout (found through git's common directory, so
every worktree shares them), never committed. `cairn-owned-issues.txt` holds the Cairn issues
agents created, which they may change freely; it starts empty. The Linear-era
`owned-issues.txt` is never read: Cairn numbers keys separately, so its keys name unrelated
tickets. `claimed-issues.txt` holds the issues agents moved to In Progress (Zach's tickets
they work on), which they may only comment on. `AGENTS_STATE_DIR` overrides the directory,
which the tests use.
"""

import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

# Cairn takes a status by name (any case) or id; these are In Progress's.
IN_PROGRESS = frozenset({"in progress", "3"})
# Variables that point git at another repository. git sets them for its own hooks, so a
# guard run inside a pre-commit check would otherwise read the wrong repository.
GIT_REPO_VARIABLES = frozenset(
    {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"}
)
# An issue key (MIT-123), matched with fullmatch: `$` passes a trailing newline, `\d` any digit.
IDENTIFIER = re.compile(r"[A-Za-z]+-[0-9]+")


def git_environment() -> dict[str, str]:
    """Return this process's environment without the variables that redirect git."""
    return {key: value for key, value in os.environ.items() if key not in GIT_REPO_VARIABLES}


def state_dir() -> Path:
    """Return the shared `.agents/` directory of the main checkout."""
    if explicit := os.environ.get("AGENTS_STATE_DIR"):
        return Path(explicit)
    common = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=True,
        env=git_environment(),
    ).stdout.strip()
    return Path(common).parent / ".agents"


def issue_list(name: str) -> Path:
    """Return the list file `name` in the state directory, creating it empty if missing."""
    path = state_dir() / name
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    return path


def owned_path() -> Path:
    """Return the owned-issues file (Cairn issues agents created)."""
    return issue_list("cairn-owned-issues.txt")


def claimed_path() -> Path:
    """Return the claimed-issues file (issues agents moved to In Progress)."""
    return issue_list("claimed-issues.txt")


def references(path: Path) -> frozenset[str]:
    """Return every issue reference in a list file, lowercased."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return frozenset(line.strip().lower() for line in lines if line.strip())


def owned_issues() -> frozenset[str]:
    """Return every Cairn issue agents created."""
    return references(owned_path())


def claimed_issues() -> frozenset[str]:
    """Return every issue agents moved to In Progress."""
    return references(claimed_path())


def record(path: Path, new: list[str]) -> None:
    """Append issue references to a list file, skipping ones already there."""
    known = references(path)
    with path.open("a", encoding="utf-8") as file:
        file.writelines(f"{ref}\n" for ref in new if ref.lower() not in known)


def normalized(value: object) -> str:
    """Return a Cairn reference (name, key or id, maybe sent as a number) compared as text."""
    return str(value).strip().lower()


def read_event() -> dict[str, object]:
    """Read the hook's JSON input from stdin."""
    event = json.load(sys.stdin)
    if not isinstance(event, dict):
        msg = "hook input is not a JSON object"
        raise TypeError(msg)
    return event


def tool_input(event: dict[str, object]) -> dict[str, object]:
    """Return the tool call's input as a dict (empty if absent)."""
    value = event.get("tool_input")
    return value if isinstance(value, dict) else {}


def deny(reason: str) -> int:
    """Explain a block on stderr (Claude Code shows it to the agent); return exit code 2."""
    print(f"Blocked: {reason}", file=sys.stderr)
    return 2


def walk(value: object) -> Iterator[object]:
    """Yield `value` and everything nested in it, parsing strings that hold JSON."""
    yield value
    if isinstance(value, dict):
        for item in value.values():
            yield from walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk(item)
    elif isinstance(value, str) and value.lstrip()[:1] in {"{", "["}:
        try:
            yield from walk(json.loads(value))
        except json.JSONDecodeError:
            return
