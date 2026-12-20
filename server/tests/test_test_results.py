"""Per-test results read from runner output (MIT-944).

Each file in `test_output/` is a real capture, with its paths replaced. `libtest_color.txt`
is a Rust test binary's output, which `cargo test` prints once per crate; `jest_color.txt` is
jest 30, which prints only failing files, and `jest_verbose.txt` jest 29 with `--verbose`.
"""

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from commons.domain.outcomes import ObservedRun
from commons.domain.reporters import PrivacyDefault
from commons.domain.test_results import TestStatus, parse_test_results
from commons.privacy.keyed import keyed_hash
from commons.privacy.test_ids import shared_test_run
from commons.service.hooks import fixed_failing_tests, fixed_test_ids

OUTPUTS = Path(__file__).parent / "test_output"
TAIL = 4000  # what the hook keeps of an output (cli/hooks.py OUTPUT_TAIL)

CALC = "tests/test_calc.py::test_"
CART = "src/cart.vi.test.js > cart > "
UNIT = "test_shapes.ShapeTest.test_"

EXPECTED: dict[str, dict[str, TestStatus]] = {
    "pytest_q.txt": {f"{CALC}needs_db": "error", f"{CALC}divides": "failed"},
    "pytest_single_fail.txt": {f"{CALC}divides": "failed"},
    "pytest_rA.txt": {
        f"{CALC}adds": "passed",
        f"{CALC}positive[1]": "passed",
        f"{CALC}positive[2]": "passed",
        f"{CALC}needs_db": "error",
        f"{CALC}divides": "failed",
    },
    "pytest_suite_pass.txt": {
        f"{CALC}adds": "passed",
        f"{CALC}divides": "passed",
        f"{CALC}positive[1]": "passed",
        f"{CALC}positive[2]": "passed",
        f"{CALC}needs_db": "passed",
    },
    "pytest_v_color.txt": {
        f"{CALC}adds": "passed",
        f"{CALC}divides": "failed",
        f"{CALC}positive[1]": "passed",
        f"{CALC}positive[2]": "passed",
        f"{CALC}slow": "skipped",
        f"{CALC}needs_db": "error",
    },
    "unittest_plain.txt": {f"{UNIT}crash": "error", f"{UNIT}perimeter": "failed"},
    "unittest_v.txt": {
        f"{UNIT}area": "passed",
        f"{UNIT}crash": "error",
        f"{UNIT}perimeter": "failed",
        f"{UNIT}volume": "skipped",
    },
    "go_plain.txt": {
        "TestDiscount": "failed",
        "TestDiscount/half": "failed",
        "example.com/shop/calc": "failed",
        "example.com/shop/util": "passed",
    },
    "go_v.txt": {
        "TestAdd": "passed",
        "TestDiscount": "failed",
        "TestDiscount/zero": "passed",
        "TestDiscount/half": "failed",
        "TestSkip": "skipped",
        "example.com/shop/calc": "failed",
        "TestTrim": "passed",
        "example.com/shop/util": "passed",
    },
    "libtest_color.txt": {
        "tests::slow": "skipped",
        "tests::adds": "passed",
        "tests::overflows": "failed",
    },
    "jest_color.txt": {"src/cart.test.js": "failed", "cart \u203a applies discount": "failed"},
    "jest_verbose.txt": {
        "src/price.test.js": "passed",
        "formats price": "passed",
        "src/cart.test.js": "failed",
        "adds an item": "passed",
        "applies discount": "failed",
        "ships abroad": "skipped",
        "cart \u203a applies discount": "failed",
    },
    "vitest_plain.txt": {"applies discount": "failed", f"{CART}applies discount": "failed"},
    "vitest_verbose_color.txt": {
        "src/price.vi.test.js > formats price": "passed",
        f"{CART}adds an item": "passed",
        f"{CART}applies discount": "failed",
        f"{CART}ships abroad": "skipped",
    },
}


def output(name: str) -> str:
    return (OUTPUTS / name).read_text(encoding="utf-8")


@pytest.mark.parametrize(("name", "expected"), EXPECTED.items())
def test_each_runners_output_gives_its_test_ids(name: str, expected: dict[str, TestStatus]) -> None:
    results = parse_test_results(output(name))
    assert results is not None
    assert results.statuses == expected
    assert not results.truncated


@pytest.mark.parametrize(
    "text",
    [
        "4 passed, 1 skipped in 0.05s",
        "Ran 4 tests in 0.001s\n\nOK",
        "test result: ok. 3 passed; 0 failed",
        "Tests:       2 passed, 2 total",
        "FAIL\nFAILED (failures=1)",
        "",
    ],
)
def test_counts_alone_give_no_ids(text: str) -> None:
    assert parse_test_results(text) is None


def test_a_cut_list_is_marked_truncated() -> None:
    """The hook keeps the last 4,000 characters; the earlier `-v` lines are gone."""
    full = output("pytest_v_long.txt")
    assert len(full) > TAIL
    results = parse_test_results(full[-TAIL:], cut=True)
    assert results is not None
    assert results.truncated
    assert results.ids("failed") == ["tests/test_many.py::test_row[117]"]
    assert "tests/test_many.py::test_row[0]" not in results.statuses


@pytest.mark.parametrize(("name", "truncated"), [("pytest_rA.txt", False), ("go_v.txt", True)])
def test_a_cut_output_is_complete_only_when_its_header_survived(
    name: str, *, truncated: bool
) -> None:
    """pytest's short summary header is still in the tail; go prints none to check."""
    results = parse_test_results(output(name), cut=True)
    assert results is not None
    assert results.truncated is truncated


def run(minute: int, failed: tuple[str, ...] = (), passed: tuple[str, ...] = ()) -> ObservedRun:
    return ObservedRun(
        command="pytest",
        exit_code=1 if failed else 0,
        at=datetime(2026, 12, 19, tzinfo=UTC) + timedelta(minutes=minute),
        failed_tests=frozenset(failed),
        passed_tests=frozenset(passed),
    )


def test_a_test_is_fixed_only_when_a_later_pass_names_it() -> None:
    x, y = "t.py::x", "t.py::y"
    runs = [run(0, failed=(x, y)), run(1, passed=(x,)), run(2)]  # the last names no ids
    assert fixed_test_ids(runs) == {x}
    assert fixed_failing_tests(runs)  # unchanged: any later pass counts there


def test_a_pass_before_the_failure_fixes_nothing() -> None:
    x = "t.py::x"
    assert fixed_test_ids([run(0, passed=(x,)), run(1, failed=(x,))]) == frozenset()


SECRET = b"install secret"


@pytest.mark.parametrize("mode", ["local", "entry"])
def test_outside_full_trace_test_ids_are_hashed(mode: PrivacyDefault) -> None:
    run: dict[str, object] = {"command": "pytest", "failed_tests": ["tests/test_acme.py::x"]}
    shared = shared_test_run(run, mode, SECRET)
    digest = keyed_hash("tests/test_acme.py::x", SECRET)
    assert shared == {"command": "pytest", "failed_tests": [f"hmac:{digest}"]}
    assert shared_test_run(shared, mode, b"server secret") == shared  # client and server apply it


def test_hashed_test_ids_cant_be_confirmed_without_the_secret() -> None:
    """MIT-983: an unkeyed sha256 of an internal test name could be confirmed by a guess."""
    test = "tests/test_acme_invoice.py::test_refund"
    ours, theirs = (shared_test_run({"failed_tests": [test]}, "entry", s) for s in (b"a", b"b"))
    assert ours != theirs
    assert hashlib.sha256(test.encode()).hexdigest() not in str(ours)
    # An older client's unkeyed hash is keyed again by the server.
    old = "sha256:" + hashlib.sha256(test.encode()).hexdigest()
    assert shared_test_run({"failed_tests": [old]}, "entry", b"a") != {"failed_tests": [old]}


def test_full_trace_keeps_test_ids_redacted() -> None:
    secret = "ghp_" + "t" * 36
    shared = shared_test_run({"passed_tests": [f"t.py::test_x[{secret}]"]}, "full_trace", SECRET)
    assert shared == {"passed_tests": ["t.py::test_x[[REDACTED:github_token]]"]}
