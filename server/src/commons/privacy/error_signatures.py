"""Turn a failing command's output into an error signature (DESIGN.md §5).

The signature is the shared key for matching attempts at the same check, for push retrieval
at failure time and for difficulty ranking. It is the most specific error line in the output,
its message with paths, line numbers, addresses, ids and literal values taken out, and the
library it came from, hashed. Identifiers stay: module, attribute and function names are what
make one error different from another.

It sits in privacy because it is what leaves the machine instead of the output: the output is
scrubbed of secrets before anything is read from it.
"""

import hashlib
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass

from commons.domain.reporters import PrivacyDefault
from commons.privacy.redaction import scrub

# Bump when a rule here changes, so old and new signatures never silently merge.
NORMALIZER_VERSION = 1
MAX_TEMPLATE_LENGTH = 300
MAX_TYPE_LENGTH = 100
MAX_LIBRARY_LENGTH = 200
HASH_LENGTH = 16


@dataclass(frozen=True)
class ErrorSignature:
    """A failure's key: two runs of the same error share it, different errors don't."""

    error_type: str
    message_template: str
    library: str | None
    hash: str
    version: int

    def as_json(self) -> dict[str, object]:
        """Return the signature as stored in a task event."""
        return asdict(self)


def shared_signature(found: dict[str, object], mode: PrivacyDefault) -> dict[str, object]:
    """Return a signature (`as_json`) as this privacy mode lets it leave the machine (MIT-994).

    Only full_trace keeps the template and library: quoted values, hosts and internal package
    names survive into them. Every other mode keeps the type and the whole signature's hash, so
    runs of the same error still match. Idempotent, so the client and the server both apply it.
    """
    return found if mode == "full_trace" else {**found, "message_template": "", "library": None}


def signature(
    error_type: str, message_template: str, library: str | None, version: int
) -> ErrorSignature:
    """Build a signature, computing its hash from the other fields."""
    key = f"{error_type}\n{message_template}\n{library or ''}"
    digest = hashlib.sha256(key.encode()).hexdigest()[:HASH_LENGTH]
    return ErrorSignature(error_type, message_template, library, digest, version)


def error_signature(output: str) -> ErrorSignature | None:
    """Return the signature of the output's most specific error, or None if it shows none."""
    text = _ANSI.sub("", scrub(output))
    for extract in _EXTRACTORS:
        found = extract(text)
        if found is not None:
            # A bare exception (`NotImplementedError`) has an empty template: its type is the key.
            error_type, message, library = found
            return signature(
                error_type[:MAX_TYPE_LENGTH],
                message_template(message),
                _library_of(text, message, library),
                NORMALIZER_VERSION,
            )
    return None


# An extractor returns (error type, raw message, library or None) for the error it knows.
_Found = tuple[str, str, str | None]

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _compiler_error(text: str) -> _Found | None:
    """Find the first Rust or TypeScript error with its code; later ones often cascade."""
    match = re.search(r"^error\[(E\d+)\]: (.+)$|\berror (TS\d+): (.+)$", text, re.MULTILINE)
    if match is None:
        return None
    return match.group(1) or match.group(3), match.group(2) or match.group(4), None


_NPM_CODE = re.compile(
    r"^npm (?:ERR!|error) code (?!ELIFECYCLE\b)(\w+)\n(?:npm (?:ERR!|error) (.*))?", re.MULTILINE
)
_NPM_LIBRARY = re.compile(
    r"Could not resolve dependency:\n.*? from (?P<a>(?:@[\w.-]+/)?[\w.-]+)@"
    r"|registry\.npmjs\.org/(?P<b>(?:@[\w.-]+/)?[\w.-]+)"
    r"|version found for (?P<c>(?:@[\w.-]+/)?[\w.-]+?)@"
)


def _npm_error(text: str) -> _Found | None:
    """Find npm's error code and the line after it, less the code it repeats."""
    match = _NPM_CODE.search(text)
    if match is None:
        return None
    code, line = match.group(1), match.group(2) or ""
    first, _, rest = line.partition(" ")
    message = (
        rest if first.lower() in {code.lower(), code[1:].lower(), f"no{code[1:].lower()}"} else line
    )
    library = _NPM_LIBRARY.search(text)
    return code, message, None if library is None else library.group(library.lastgroup or 0)


_RESOLVERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ResolutionImpossible", re.compile(r"^ERROR: (Cannot install .+?) because", re.MULTILINE)),
    (
        "NoMatchingDistribution",
        re.compile(r"^ERROR: (No matching distribution found for \S+)", re.MULTILINE),
    ),
    (  # uv
        "NoSolution",
        re.compile(
            r"No solution found when resolving dependencies:?\n\s*(?:cause:|[╰─▶ ]+)\s*(.+)"
        ),
    ),
)


def _resolver_error(text: str) -> _Found | None:
    """Find a pip or uv resolver conflict, or a requirement no index has."""
    for error_type, pattern in _RESOLVERS:
        match = pattern.search(text)
        if match is not None:
            return error_type, match.group(1), None
    return None


_PANICS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("go test", re.compile(r"^--- FAIL: .+\n\s+\S+_test\.go:\d+: (.+)$", re.MULTILINE)),
    ("go build", re.compile(r"^\S+\.go:\d+(?::\d+)?: (.+)$", re.MULTILINE)),
    ("go panic", re.compile(r"^panic: (.+)$", re.MULTILINE)),
    ("rust panic", re.compile(r"panicked at \S+:\n(.+)$", re.MULTILINE)),
)


def _go_or_rust_runtime(text: str) -> _Found | None:
    """Find the first Go compile error, failing Go test or panic, or Rust panic."""
    for error_type, pattern in _PANICS:
        match = pattern.search(text)
        if match is not None:
            return error_type, match.group(1), None
    return None


_PYTHON_EXCEPTION = re.compile(r"(?P<type>[A-Za-z_][\w.]*)(?:: (?P<message>.*))?")
_PYTEST_LOCATION = re.compile(r"^\S+:\d+: (\w[\w.]*)$", re.MULTILINE)


def _pytest_error(text: str) -> _Found | None:
    """Read the last `E ` block pytest printed: its exception, or the failed assertion."""
    blocks = re.findall(r"(?:^E {2,}.*\n?)+", text, re.MULTILINE)
    if not blocks:
        return None
    lines = [line[1:].strip() for line in blocks[-1].splitlines()]
    for line in lines:
        match = _PYTHON_EXCEPTION.fullmatch(line)
        if match and match.group("message") is not None:
            return match.group("type"), match.group("message"), None
    after = _PYTEST_LOCATION.search(text, text.rindex(blocks[-1]))
    return (after.group(1) if after else "AssertionError"), lines[0], None


def _python_traceback(text: str) -> _Found | None:
    """Read the exception line that ends the last Python traceback."""
    start = text.rfind("Traceback (most recent call last):")
    if start < 0:
        return None
    for line in text[start:].splitlines()[1:]:
        if line.strip() and not line[0].isspace():
            match = _PYTHON_EXCEPTION.fullmatch(line.strip())
            return (
                None if match is None else (match.group("type"), match.group("message") or "", None)
            )
    return None


# pytest's short summary (`FAILED id - Type: message`, `ERROR id - ...`) and `--tb=line`
# (`path.py:3: Type: message`): what is left when the output was cut to its tail.
_PYTEST_SHORT = re.compile(
    r"^(?:(?:FAILED|ERROR) \S.*? - |\S+\.py:\d+: (?!\w*Warning\b))(.+)$", re.MULTILINE
)


def _pytest_summary(text: str) -> _Found | None:
    """Read the last pytest short-summary or `--tb=line` line that names an error."""
    for line in reversed(_PYTEST_SHORT.findall(text)):
        match = _PYTHON_EXCEPTION.fullmatch(line.strip())
        if match is not None:
            return match.group("type"), match.group("message") or "", None
        if line.startswith("assert "):
            return "AssertionError", line, None
    return None


_JS_EXCEPTION = re.compile(
    r"^(?P<type>(?:[A-Za-z_][\w.]*)?(?:Error|Exception))(?: \[(?P<code>\w+)\])?: (?P<message>.+)$",
    re.MULTILINE,
)
_JEST = re.compile(r"^\s*● .+\n\n\s+(.+)$", re.MULTILINE)


def _thrown_error(text: str) -> _Found | None:
    """Find the last `SomeError: message` line (Node, Python, vitest), or jest's expectation."""
    found = list(_JS_EXCEPTION.finditer(text))
    if found:
        match = found[-1]
        return match.group("code") or match.group("type"), match.group("message"), None
    jest = _JEST.search(text)
    return None if jest is None else ("jest", jest.group(1), None)


def _generic_error(text: str) -> _Found | None:
    """Find the last line that starts with `error:` or `fatal:`, in any case."""
    found = re.findall(
        r"^\s*(?:error|fatal)(?:\[\w+\])?:\s*(\S.*)$", text, re.MULTILINE | re.IGNORECASE
    )
    return ("error", found[-1], None) if found else None


# Most specific first. Compilers and resolvers print their own codes; runtimes print an
# exception type; the generic `error:` line is the last resort.
_EXTRACTORS: tuple[Callable[[str], _Found | None], ...] = (
    _compiler_error,
    _npm_error,
    _resolver_error,
    _go_or_rust_runtime,
    _pytest_error,
    _python_traceback,
    _pytest_summary,
    _thrown_error,
    _generic_error,
)

# Libraries an error names. Relative imports (`./x`) are the project's own and never match.
_NAMED_LIBRARY = re.compile(
    r"No module named '(?P<py>\w+)"
    r"|Cannot find (?:module|package) '(?P<js>(?:@[\w.-]+/)?\w[\w.-]*)"
    r"|(?:missing a crate named|can't find crate for) `(?P<rs>\w+)`"
    r"|providing package (?P<go>[\w-]+\.[\w.-]+/[\w./-]+)"
    r"|^(?:Cannot install|No matching distribution found for|Because(?: there is no version of)?) "
    r"(?P<pip>[A-Za-z][\w.-]*?)"
    r"(?=[=<>!~\[ ,]|$)"
)
# Where dependencies live on disk. The first such frame of the failing error's own frames
# (the last traceback or pytest failure block, else the whole output) is the top non-project frame.
_LIBRARY_PATH = re.compile(
    r"(?:site|dist)-packages/(?P<py>[A-Za-z_]\w*)"
    r"|node_modules/(?P<js>(?:@[\w.-]+/)?(?!\.)[\w.-]+)"
    r"|registry/src/[^/\s]+/(?P<rs>[A-Za-z][\w-]*?)-\d"
    r"|pkg/mod/(?P<go>[^@\s]+)@"
)

# A library's warning is not the failure: pytest prints it in its own section.
_WARNINGS_SUMMARY = re.compile(r"^=+ warnings summary =+$.*?(?=^=+ |\Z)", re.MULTILINE | re.DOTALL)
# The header of one failed test (`____ test_add ____`); frame separators are `_ _ _`.
_PYTEST_FAILURE = re.compile(r"^_{3,} \S.* _{3,}$", re.MULTILINE)


def _library_of(text: str, message: str, found: str | None) -> str | None:
    """Return the library the error came from: named by its tool, its message, or a path."""
    if found is None:
        frames = _WARNINGS_SUMMARY.sub("", text)
        headers = [match.start() for match in _PYTEST_FAILURE.finditer(frames)]
        frames = frames[max(frames.rfind("Traceback"), *headers, 0) :]
        match = _NAMED_LIBRARY.search(message) or _LIBRARY_PATH.search(frames)
        found = None if match is None else match.group(match.lastgroup or 0)
    return None if found is None else found.lower()[:MAX_LIBRARY_LENGTH]


_IDENTIFIER = re.compile(r"[A-Za-z_@$][\w.@$/:-]*")
_SUBSTITUTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE), "<url>"),
    (
        re.compile(
            r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE
        ),
        "<uuid>",
    ),
    (re.compile(r"\b0x[0-9a-f]+\b", re.IGNORECASE), "<addr>"),
    # Absolute, home and relative paths, never a module path (`github.com/x/y`, `a/b`).
    (
        re.compile(r"(?:\b[A-Za-z]:\\|~/|\.{1,2}/|(?<![\w.<>/])/(?=[\w.~@-]))[^\s'\"`(),;:]+"),
        "<path>",
    ),
    (re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,}\b", re.IGNORECASE), "<hex>"),
)
# A number that is not part of a word, a version (`1.2`) or a requirement (`<3`, `==2`, `@18`).
_NUMBER = re.compile(r"(?<![\w.<>~^@!-])(?<![<>=!~]=)-?\d+(?!\w|\.\d)")
_QUOTED = re.compile(r"(?<!\w)(['\"`])(.*?)\1(?!\w)")


def message_template(message: str) -> str:
    """Return the message less what varies between runs of the same error."""
    template = message[: MAX_TEMPLATE_LENGTH * 4]
    for pattern, placeholder in _SUBSTITUTIONS:
        template = pattern.sub(placeholder, template)
    template = _QUOTED.sub(_literal, template)
    template = _NUMBER.sub("<n>", template)
    return " ".join(template.split())[:MAX_TEMPLATE_LENGTH]


def _literal(match: re.Match[str]) -> str:
    """Keep a quoted name (`'requests'`, `` `serde` ``), hide a quoted value."""
    quote, inner = match.group(1), match.group(2)
    return match.group(0) if _IDENTIFIER.fullmatch(inner) else f"{quote}<v>{quote}"
