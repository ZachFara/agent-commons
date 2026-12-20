"""Per-test results read from a test runner's output (MIT-944, DESIGN note section 8).

A recovery is strongest evidence when the same test id fails and later passes. Only lines
that name a test are read; an output with only counts gives no ids, never a guess.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

TestStatus = Literal["passed", "failed", "error", "skipped"]

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|[\x00-\x08\x0b\x0c\x0e-\x1f]")
MAX_TEST_ID_LENGTH = 300
# When two lines disagree about one id (go's parent and subtest lines, reruns), the worse wins.
_RANK: dict[TestStatus, int] = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}

_WORDS: dict[str, TestStatus] = {
    "PASSED": "passed",
    "XPASS": "passed",
    "FAILED": "failed",
    "ERROR": "error",
    "SKIPPED": "skipped",
    "XFAIL": "skipped",
    "ok": "passed",
    "FAIL": "failed",
    "skipped": "skipped",
    "expected failure": "skipped",
    "unexpected success": "failed",
    "PASS": "passed",
    "SKIP": "skipped",
    "ignored": "skipped",
    "✓": "passed",
    "√": "passed",
    "✕": "failed",
    "\u00d7": "failed",  # multiplication sign
    "○": "skipped",
    "↓": "skipped",
}


def _unittest_id(name: str, where: str) -> str:
    """`test_x (pkg.Case.test_x)` (3.11+) and `test_x (pkg.Case)` both give `pkg.Case.test_x`."""
    return where if where.endswith(f".{name}") else f"{where}.{name}"


@dataclass(frozen=True)
class _Form:
    """One way a runner names a test on a line: the pattern, and how to read a match."""

    pattern: re.Pattern[str]
    read: Callable[[re.Match[str]], tuple[str, str]]  # (test id, status word)
    # A line printed before this form's lines; if a cut output lacks it, lines may be missing.
    header: re.Pattern[str] | None = None


def _groups(match: re.Match[str]) -> tuple[str, str]:
    return match["id"], match["status"]


_FORMS: tuple[_Form, ...] = (
    # pytest -v: `tests/test_a.py::test_x PASSED   [ 50%]`
    _Form(
        re.compile(r"^(?P<id>\S+::\S.*?) (?P<status>PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b"),
        _groups,
        re.compile(r"test session starts"),
    ),
    # pytest short summary (-ra, -rA): `FAILED tests/test_a.py::test_x - AssertionError`
    _Form(
        re.compile(
            r"^(?P<status>PASSED|FAILED|ERROR|XFAIL|XPASS) (?P<id>\S+::.+?|\S+\.py)(?: - .*)?$"
        ),
        _groups,
        re.compile(r"short test summary info"),
    ),
    # unittest -v: `test_x (pkg.Case.test_x) ... ok`
    _Form(
        re.compile(
            r"^(?P<name>\w+) \((?P<where>[\w.]+)\) \.\.\. "
            r"(?P<status>ok|FAIL|ERROR|skipped|expected failure|unexpected success)\b"
        ),
        lambda m: (_unittest_id(m["name"], m["where"]), m["status"]),
    ),
    # unittest failure blocks: `FAIL: test_x (pkg.Case.test_x)`
    _Form(
        re.compile(r"^(?P<status>FAIL|ERROR): (?P<name>\w+) \((?P<where>[\w.]+)\)"),
        lambda m: (_unittest_id(m["name"], m["where"]), m["status"]),
    ),
    # go test: `--- FAIL: TestX/sub (0.00s)`
    _Form(re.compile(r"^\s*--- (?P<status>PASS|FAIL|SKIP): (?P<id>\S+) \("), _groups),
    # go test packages: `ok  \texample.com/shop/util\t0.19s`, `FAIL\texample.com/shop\t0.37s`
    _Form(re.compile(r"^(?P<status>ok|FAIL)\s+(?P<id>\S+)\s+(?:[\d.]+s|\(cached\))"), _groups),
    # jest files (`PASS src/a.test.js`) and vitest failures (`FAIL  src/a.test.ts > s > name`)
    _Form(re.compile(r"^\s*(?P<status>PASS|FAIL)\s+(?P<id>\S.*?)\s*$"), _groups),
    # jest --verbose and vitest marks: `✓ adds an item (4 ms)`, `✕ name`; vitest also
    # prints a multiplication sign (U+00D7) for failures and its own `RUN  v5.1.2` header
    _Form(
        re.compile(
            r"^\s*(?P<status>[✓√✕\u00d7○↓])\s+(?:skipped |todo )?(?P<id>.+?)"
            r"(?: \(\d+ tests?[^)]*\))?(?: \(\d+(?:\.\d+)? ?m?s\)| \d+(?:\.\d+)?m?s)?\s*$"
        ),
        _groups,
        re.compile(r"^\s*RUN\s+v\d", re.MULTILINE),  # vitest; jest prints no header
    ),
    # jest failure blocks, `● describe > test` with U+203A for `>`; `● Console` has none
    _Form(re.compile(r"^\s*● (?P<id>.+ \u203a .+?)\s*$"), lambda m: (m["id"], "FAIL")),
    # cargo test (libtest): `test tests::adds ... ok`
    _Form(
        re.compile(r"^test (?P<id>.+?) \.\.\. (?P<status>ok|FAILED|ignored)\b"),
        _groups,
        re.compile(r"^running \d+ tests?$", re.MULTILINE),
    ),
)


@dataclass(frozen=True)
class ParsedTests:
    """Each test id a run's output named, with its status."""

    statuses: dict[str, TestStatus]
    # The output was cut and may have lost ids before the tail: missing from `passed` is no
    # evidence that a test didn't pass.
    truncated: bool

    def ids(self, *statuses: TestStatus) -> list[str]:
        """Return the ids with any of these statuses, sorted."""
        return sorted(test for test, status in self.statuses.items() if status in statuses)


def parse_test_results(output: str, *, cut: bool = False) -> ParsedTests | None:
    """Return the test ids the output names and their statuses; None if it names none.

    `cut` says the output is the tail of a longer one. Then the results are `truncated`
    unless every form the ids came from still has its header in the tail.
    """
    text = _ANSI.sub("", output.replace("\r\n", "\n"))
    statuses: dict[str, TestStatus] = {}
    used: set[int] = set()
    for line in text.splitlines():
        for index, form in enumerate(_FORMS):
            match = form.pattern.search(line)
            if match is None:
                continue
            test, word = form.read(match)
            status = _WORDS[word]
            old = statuses.get(test)
            if len(test) <= MAX_TEST_ID_LENGTH and (old is None or _RANK[status] >= _RANK[old]):
                statuses[test] = status
            used.add(index)
            break
    if not statuses:
        return None
    headers = [_FORMS[index].header for index in used]
    truncated = cut and any(header is None or not header.search(text) for header in headers)
    return ParsedTests(statuses, truncated)
