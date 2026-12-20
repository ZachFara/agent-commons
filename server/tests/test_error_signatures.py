"""Error signatures over real runner output (fixtures/errors, one captured output per file)."""

import json
import re
from itertools import combinations
from pathlib import Path

import pytest

from commons.privacy.error_signatures import error_signature, message_template, signature
from commons.privacy.secrets import redact
from test_secrets import CASES

CORPUS = Path(__file__).parent / "fixtures" / "errors"
EXPECTED: dict[str, list[str | None]] = json.loads(
    (CORPUS / "expected.json").read_text(encoding="utf-8")
)
# One error printed two ways (tsc plain and --pretty), so one signature.
SAME_ERROR = {frozenset({"ts_errors", "ts_pretty"})}


def output(name: str) -> str:
    return (CORPUS / f"{name}.txt").read_text(encoding="utf-8")


def test_the_corpus_covers_every_ecosystem() -> None:
    assert {path.stem for path in CORPUS.glob("*.txt")} == set(EXPECTED)
    prefixes = {name.split("_")[0] for name in EXPECTED}
    assert {"py", "pytest", "node", "jest", "ts", "rust", "go", "npm", "pip", "uv"} <= prefixes
    assert len(EXPECTED) >= 30


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_type_template_and_library(name: str) -> None:
    found = error_signature(output(name))
    assert found is not None
    assert [found.error_type, found.message_template, found.library] == EXPECTED[name]
    assert re.fullmatch(r"[0-9a-f]{16}", found.hash)
    assert found.version == 1


def moved(text: str) -> str:
    """The same failure in another checkout, with every line number shifted."""
    text = text.replace("/home/dev/work", "/var/lib/ci/builds/7f3a2c/other-project")
    text = text.replace("/home/dev", "/Users/someone")
    text = re.sub(r"(line |\.(?:py|js|mjs|ts|go|rs)[:(])(\d+)", _shift, text)
    return re.sub(r"(\.(?:py|js|mjs|ts|go|rs)[:(]\d+[:,])(\d+)", _shift, text)


def _shift(match: re.Match[str]) -> str:
    return f"{match.group(1)}{int(match.group(2)) + 17}"


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_paths_and_line_numbers_do_not_change_the_hash(name: str) -> None:
    text = output(name)
    assert error_signature(moved(text)) == error_signature(text)


def test_a_library_warning_does_not_change_the_hash() -> None:
    text = output("pytest_warning_summary")
    start = text.index("=" * 31 + " warnings summary")
    without = text[:start] + text[text.index("=" * 27 + " short test summary") :]
    assert "site-packages" not in without
    assert error_signature(text) == error_signature(without)


def test_different_errors_have_different_hashes() -> None:
    hashes = {name: error_signature(output(name)) for name in EXPECTED}
    for a, b in combinations(sorted(hashes), 2):
        first, second = hashes[a], hashes[b]
        assert first is not None
        assert second is not None
        assert (first.hash == second.hash) == (frozenset({a, b}) in SAME_ERROR), (a, b)


@pytest.mark.parametrize(
    ("message", "template"),
    [
        ("at 0x7f3a2c1b in 3f9c2a1e7b", "at <addr> in <hex>"),
        ("job 123e4567-e89b-12d3-a456-426614174000 failed", "job <uuid> failed"),
        ("read C:\\Users\\x\\a.txt and ~/b and ./c/d.py", "read <path> and <path> and <path>"),
        ("expected 'hello world' got `left == right`", "expected '<v>' got `<v>`"),
        (
            "requires numpy>=1.26,<3 and node@18, got 2.0.1",
            "requires numpy>=1.26,<3 and node@18, got 2.0.1",
        ),
        ("port=8080 retries=3 utf-8 int64 E0432", "port=<n> retries=<n> utf-8 int64 E0432"),
        (
            "doesn't match 'api.v2' in pkg github.com/a/b",
            "doesn't match 'api.v2' in pkg github.com/a/b",
        ),
        ("see https://x.dev/e?id=4 // note", "see <url> // note"),
    ],
)
def test_templating_rules(message: str, template: str) -> None:
    assert message_template(message) == template


def test_a_changed_normalizer_version_is_kept_apart() -> None:
    old, new = signature("E", "m", None, 1), signature("E", "m", None, 2)
    assert old.hash == new.hash
    assert (old.version, new.version) == (1, 2)


def test_output_without_an_error_has_no_signature() -> None:
    assert error_signature("collected 3 items\n\n3 passed in 0.10s\n") is None
    assert error_signature("") is None
    warned = "/home/dev/proj/app.py:3: DeprecationWarning: use load\n3 passed, 1 warning in 0.1s\n"
    assert error_signature(warned) is None


def secret_in(text: str) -> str:
    """The longest word of a planted case that redaction removes."""
    kept = redact(text).text
    words = [w for w in re.split(r"[\s=\"':@/\\\\]+", text) if len(w) >= 3 and w not in kept]
    return max(words, key=len)


PLANTED = [
    'Traceback (most recent call last):\n  File "app.py", line 3\nValueError: {}\n',
    "Traceback (most recent call last):\n  File \"app.py\", line 3\nKeyError: '{}'\n",
    "E       RuntimeError: login failed for {}\n\napp_test.py:9: RuntimeError\n",
    "Error: {}\n    at main (/srv/app/index.js:4:9)\n",
    "npm error code E401\nnpm error 401 Unauthorized - {}\n",
    "error: {}\n",
]


@pytest.mark.parametrize("shape", PLANTED)
@pytest.mark.parametrize(("text", "kind"), [(case[0], case[1]) for case in CASES])
def test_no_secret_survives_into_the_template(shape: str, text: str, kind: str) -> None:
    found = error_signature(shape.format(text))
    assert found is not None, kind
    secret = secret_in(text)
    assert secret not in found.message_template
    assert secret not in json.dumps(found.as_json())
