"""What hooks observe about a task (decision 0016)."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from commons.domain.reporters import PrivacyDefault

# Mirrors the Postgres enum task_event_kind.
TaskEventKind = Literal["test_run", "file_change", "command_run", "prompt", "env_change"]

# A runner must stand alone as a word at a command position: `cat pytest.ini` doesn't count.
_START = r"(?:^|[\s(/])"
_END = r"(?=\s|$|\))"

# Commands that run tests (DESIGN.md §5). Users add more with `test_runners` in the config.
BUILTIN_TEST_RUNNERS: tuple[str, ...] = tuple(
    _START + body + _END
    for body in (
        r"pytest",
        r"python[0-9.]* -m (?:pytest|unittest)",
        r"(?:npm|pnpm|yarn|bun) (?:run )?test",
        r"cargo (?:test|nextest)",
        r"go test",
        r"(?:jest|vitest|mocha|rspec|phpunit|tox|nox|ctest)",
        r"(?:mvn|gradle|gradlew)\b[^|;&]*\btest",
        r"(?:dotnet|mix|deno|swift) test",
        r"make test",
    )
)

# Installing a test runner is not running tests; the install push path (MIT-952) reads it too.
INSTALL = re.compile(
    r"\b(?:pip[0-9.]* install|uv (?:pip install|add|tool install)|npm (?:i|install|add)|"
    r"(?:yarn|pnpm|bun|poetry) add|brew install|apt(?:-get)? install|cargo (?:install|add)|"
    r"go (?:get|install))\b"
)
_SEGMENTS = re.compile(r"&&|\|\||[;|\n]")
_SEPARATORS = re.compile(r"(&&|\|\||[;|\n])")

# Runner summary lines, checked failures first. A pipe (`pytest | tail`) reports its last
# command's exit code, so when the shell says 0 the summary is the only evidence left.
_FAILED_SUMMARIES: tuple[tuple[re.Pattern[str], int], ...] = (
    # pytest; never "0 failed", which cargo's passing summary prints (MIT-1040)
    (re.compile(r"\b[1-9]\d* (?:failed|errors?)\b[^\n]*\bin [\d.]+s"), 1),
    (re.compile(r"\bno tests ran in [\d.]+s"), 5),  # pytest
    (re.compile(r"^FAILED \((?:failures|errors)=", re.MULTILINE), 1),  # unittest
    (re.compile(r"^test result: FAILED\b", re.MULTILINE), 101),  # cargo
    # cargo: the tests never compiled, or a test binary failed
    (re.compile(r"^error: (?:could not compile|test failed, to rerun)\b", re.MULTILINE), 101),
    (re.compile(r"^(?:--- )?FAIL\b", re.MULTILINE), 1),  # go test
    (re.compile(r"^\s*Tests:?\s[^\n]*\b\d+ failed", re.MULTILINE), 1),  # jest, vitest
    (re.compile(r"^\s*Summary \[[^\]]*\][^\n]*\b[1-9]\d* failed", re.MULTILINE), 100),  # nextest
)
_PASSED_SUMMARIES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b\d+ passed\b[^\n]*\bin [\d.]+s"),  # pytest
    re.compile(r"^OK\b", re.MULTILINE),  # unittest
    re.compile(r"^test result: ok\b", re.MULTILINE),  # cargo
    re.compile(r"^ok\s", re.MULTILINE),  # go test
    re.compile(r"^\s*Tests:?\s[^\n]*\b\d+ passed", re.MULTILINE),  # jest, vitest
    re.compile(r"^\s*Summary \[[^\]]*\] +\d+ tests? run: \d+ passed", re.MULTILINE),  # nextest
)

# A summary that counts at least one test run: what a quiet pass (`pytest -q`) is trusted on.
# pytest, jest, vitest and cargo say "N passed", unittest "Ran N tests", go test "ok pkg 0.1s".
_RAN_TESTS = re.compile(
    r"\b[1-9]\d* passed\b|^Ran [1-9]\d* tests?\b|^ok\s+\S+\s+[\d.]+s", re.MULTILINE
)
_EXIT_CODE = re.compile(r"^Exit code (\d+)")
TIMED_OUT = 124  # a Bash call Claude Code timed out, as timeout(1) reports one

# Context7's query-docs under any MCP server name: mcp__context7__, mcp__claude_ai_Context7__,
# mcp__plugin_context7_context7__. resolve-library-id only finds ids and is not recorded.
_DOC_QUERY_TOOL = re.compile(r"mcp__.+__query-docs")
_LIBRARY_ID = re.compile(r"/[\w.-]+/[\w.-]+(?:/[\w.-]+)?", re.ASCII)
MAX_LIBRARY_ID_LENGTH = 200


@dataclass(frozen=True)
class DocLookup:
    """One Context7 query-docs call: which library and version, and what was asked."""

    library_id: str  # /org/project
    version: str  # the id's third segment, "" if it named none
    query: str | None


@dataclass(frozen=True)
class DocLookupRecord:
    """What the store keeps about one doc lookup, already cut down for its privacy mode."""

    task_id: UUID
    privacy_mode: PrivacyDefault
    library_id: str
    version: str
    query: str | None


def split_library_id(library_id: str) -> tuple[str, str] | None:
    """Split a Context7 id (`/vercel/next.js/v16.2.9`) into library and version; None if bad."""
    if len(library_id) > MAX_LIBRARY_ID_LENGTH or not _LIBRARY_ID.fullmatch(library_id):
        return None
    _, org, project, *version = library_id.split("/")
    return f"/{org}/{project}", "".join(version)


def doc_lookup(tool_name: str, tool_input: object) -> DocLookup | None:
    """Return the lookup a query-docs call made, or None for any other tool or a bad id.

    Only the tool's input is read. The library id is `libraryId`, or
    `context7CompatibleLibraryID` in older Context7 servers.
    """
    if not _DOC_QUERY_TOOL.fullmatch(tool_name) or not isinstance(tool_input, Mapping):
        return None
    library_id = tool_input.get("libraryId", tool_input.get("context7CompatibleLibraryID"))
    split = split_library_id(library_id) if isinstance(library_id, str) else None
    if split is None:
        return None
    query = tool_input.get("query")
    return DocLookup(*split, query=query if isinstance(query, str) else None)


@dataclass(frozen=True)
class ToolUse:
    """One tool call from a PostToolUse or PostToolUseFailure hook."""

    session_id: str
    tool_name: str
    command: str | None  # Bash only
    file_path: str | None  # Edit/Write/MultiEdit only
    new_text: str | None  # text an edit introduced
    exit_code: int | None  # Bash only; None if unknown (e.g. interrupted)
    old_text: str | None = None  # text an edit replaced: evidence of acting on a fix too
    output: str | None = None  # Bash only; read for summary, test ids, error signature; not stored
    output_cut: bool = False  # `output` is the tail of a longer output
    doc_lookup: DocLookup | None = None  # Context7 query-docs only
    description: str | None = None  # Bash only: what the agent said the command does
    project_dir: str | None = None  # paths under it stay in a command's key, made relative
    agent_id: str | None = None  # the subagent that made the call; None for the main agent


# The outcomes token columns are int4. Cache reads re-read the context on every call, so a long
# task can pass this; counts are clamped to it rather than losing the turn's `used`.
MAX_TOKENS = 2**31 - 1


@dataclass(frozen=True)
class TaskCost:
    """What the task cost after a retrieval (DESIGN.md §3), summed from the transcript."""

    tokens_in: int  # input, cache creation and cache read tokens
    tokens_out: int
    wall_clock_seconds: float


def is_install_command(command: str) -> bool:
    """Return whether a shell command installs packages (pip, uv add, npm install...)."""
    return INSTALL.search(command) is not None


def is_test_command(command: str, extra_patterns: Sequence[str] = ()) -> bool:
    """Return whether any segment of a shell command runs tests."""
    return any(_runs_tests(segment, extra_patterns) for segment in _SEGMENTS.split(command))


def _runs_tests(segment: str, extra_patterns: Sequence[str]) -> bool:
    patterns = (*BUILTIN_TEST_RUNNERS, *extra_patterns)
    return not INSTALL.search(segment) and any(re.search(p, segment.strip()) for p in patterns)


def observed_exit_code(
    command: str, exit_code: int | None, output: str, extra_patterns: Sequence[str] = ()
) -> int | None:
    """Return the test run's exit code, trusting a runner summary over a 0 the shell masked.

    Agents usually run `pytest -q 2>&1 | tail -20`, whose exit code is tail's. A failure the
    shell reported is kept; a masked 0 with no summary is unknown (None), never a pass.
    """
    if exit_code != 0:
        return exit_code
    summary = summary_exit_code(output)
    if summary is not None:
        return summary
    return None if _masks_exit_code(command, extra_patterns) else 0


def summary_exit_code(output: str) -> int | None:
    """Return the exit code a runner summary in the output reports, failures first; None if none."""
    for pattern, code in _FAILED_SUMMARIES:
        if pattern.search(output):
            return code
    return 0 if any(pattern.search(output) for pattern in _PASSED_SUMMARIES) else None


def summary_lines(output: str) -> list[tuple[int, int]]:
    """Return each runner summary line: where it ends and its exit code, a failure winning.

    One line per summary: jest's `Tests: 1 failed, 5 passed` reads as one failure, not two.
    """
    lines: dict[int, tuple[int, int]] = {}
    for pattern, code in (*_FAILED_SUMMARIES, *((p, 0) for p in _PASSED_SUMMARIES)):
        for match in pattern.finditer(output):
            end = output.find("\n", match.start())
            end = len(output) if end < 0 else end
            lines.setdefault(output.rfind("\n", 0, match.start()), (end, code))
    return sorted(lines.values())


def ran_tests(output: str) -> bool:
    """Whether the output's runner summary counts at least one test (not `pytest --version`)."""
    return bool(_RAN_TESTS.search(output))


def _masks_exit_code(command: str, extra_patterns: Sequence[str]) -> bool:
    """Whether a command after the last test runner decides the exit code (`|`, `||`, `;`)."""
    parts = _SEPARATORS.split(command)
    segments, separators = parts[0::2], parts[1::2]
    runs = [i for i, segment in enumerate(segments) if _runs_tests(segment, extra_patterns)]
    if not runs:
        return False
    after = set(separators[runs[-1] :]) - {"&&"}
    if "pipefail" in command:
        after.discard("|")
    return bool(after)


def exit_code_from_error(error: str) -> int | None:
    """Parse the exit code from Claude Code's Bash failure text ("Exit code 3 ..."), else None."""
    match = _EXIT_CODE.match(error)
    return int(match.group(1)) if match else None


MAX_COMMAND_LENGTH = 2000


def command_tail(command: str) -> str:
    """Keep a test run's command short: its last characters, where the runner usually is."""
    return command[-MAX_COMMAND_LENGTH:]
