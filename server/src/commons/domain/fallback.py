"""The fallback on a miss (MIT-966): which outside source a failure goes to, and what is kept.

No single source covers everything (design note section 7). API errors (a renamed function,
wrong arguments, a missing export) are what docs answer, so they go to Context7, which is off by
default because its API costs money. Runtime, build and environment errors (resolver
conflicts, platforms, native crashes, version mismatches) are what Commons mostly holds and
docs rarely mention, so they go to the package's GitHub issues and release notes.

Everything here is pure: the router is regexes over the error text, never a model.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Literal

from commons.domain.errors import InvalidInputError
from commons.domain.tlds import TLDS

ErrorKind = Literal["api", "runtime"]
# Mirrors the Postgres enum fallback_source.
FallbackSource = Literal["github_issue", "changelog", "docs"]
Ecosystem = Literal["pypi", "npm", "crates"]

# Checked first: an ImportError can be a missing system library, a resolver error can name an
# attribute. These are the problems docs rarely cover.
_RUNTIME = re.compile(
    r"ResolutionImpossible|conflicting dependencies|dependency conflict|ERESOLVE"
    r"|Could not resolve dependency|No matching distribution|Could not find a version"
    r"|No solution found when resolving|requires a different Python|Requires-Python"
    r"|not supported on this platform|unsupported platform|EBADPLATFORM|EBADENGINE"
    r"|is not a supported wheel|wrong ELF class|incompatible architecture|GLIBC\S* not found"
    r"|Segmentation fault|SIGSEGV|SIGABRT|core dumped|Illegal instruction"
    r"|Failed building wheel|Failed to build|error: command '[^']+' failed|CMake Error"
    r"|gyp ERR|linking with `cc` failed|ld: library not found"
    r"|version mismatch|was compiled against|compiled using NumPy|module compiled against"
    r"|ModuleNotFoundError|Cannot find module|Cannot find package|ERR_MODULE_NOT_FOUND",
    re.IGNORECASE,
)
# A library's API changed under the code: renamed or removed names, changed signatures.
_API = re.compile(
    r"AttributeError|ImportError|cannot import name|unexpected keyword argument"
    r"|missing \d+ required (?:positional|keyword)|takes \d+ positional arguments? but"
    r"|\bTS(?:2305|2339|2345|2551|2554|2724)\b|has no exported member|is not a function"
    r"|does not provide an export named|is not exported|undefined symbol"
    r"|\bE0(?:412|425|432|599)\b|no method named|cannot find function",
    re.IGNORECASE,
)


def route(error: str) -> ErrorKind | None:
    """Return the kind of error the text shows, or None if it is neither kind."""
    if _RUNTIME.search(error):
        return "runtime"
    if _API.search(error):
        return "api"
    return None


@dataclass(frozen=True)
class Package:
    """The package an error points at, and the version installed if the caller said."""

    ecosystem: Ecosystem
    name: str
    installed: str | None = None


# Named in the message, most specific first.
_NAMED: tuple[tuple[Ecosystem, re.Pattern[str]], ...] = (
    ("pypi", re.compile(r"cannot import name '\w+' from '([\w.]+)'")),
    ("pypi", re.compile(r"No module named '([\w.]+)'")),
    ("npm", re.compile(r"Cannot find (?:module|package) '((?:@[\w.-]+/)?[\w.-]+)")),
    (
        "npm",
        re.compile(
            r"Could not resolve dependency:\s+(?:npm ERR!\s+)?peer ((?:@[\w.-]+/)?[\w.-]+)@"
        ),
    ),
)
# A frame inside an installed package.
_SITE_PACKAGES = re.compile(r"(?:site|dist)-packages[/\\]([A-Za-z_][\w.-]*)")
_NODE_MODULES = re.compile(r"node_modules[/\\]((?:@[\w.-]+[/\\])?[\w.-]+)")
_CARGO = re.compile(r"\.cargo[/\\]registry[/\\]src[/\\][^/\\]+[/\\]([A-Za-z][\w-]*?)-\d")
_LANGUAGES: dict[str, Ecosystem] = {
    "python": "pypi",
    "javascript": "npm",
    "typescript": "npm",
    "node": "npm",
    "rust": "crates",
}
LANGUAGE_OF: dict[Ecosystem, str] = {"pypi": "python", "npm": "javascript", "crates": "rust"}


def find_package(error: str, environment: dict[str, object] | None) -> Package | None:
    """Return the package the error points at, else the caller's only library, else None.

    Python tracebacks end at the failing frame and Node stacks start at it, so the last
    site-packages frame and the first node_modules frame are the library's.
    """
    found = _named(error) or _from_frames(error)
    libraries = (environment or {}).get("libraries")
    versions = (
        {str(k).lower(): str(v) for k, v in libraries.items()}
        if isinstance(libraries, dict)
        else {}
    )
    if found is None:
        language = str((environment or {}).get("language", "")).split(" ")[0].lower()
        if len(versions) != 1 or language not in _LANGUAGES:
            return None
        found = (_LANGUAGES[language], next(iter(versions)))
    ecosystem, name = found
    return Package(ecosystem, name, versions.get(name.lower()))


def _named(error: str) -> tuple[Ecosystem, str] | None:
    for ecosystem, pattern in _NAMED:
        if match := pattern.search(error):
            name = match[1].split(".")[0] if ecosystem == "pypi" else match[1]
            return ecosystem, name
    return None


def _from_frames(error: str) -> tuple[Ecosystem, str] | None:
    if python := _SITE_PACKAGES.findall(error):
        # A module directory or file: `numpy`, `six.py`; never a dist-info folder.
        modules = [m.removesuffix(".py") for m in python if not m.endswith((".dist-info", ".pth"))]
        if modules:
            return "pypi", modules[-1].lstrip("_")
    if node := _NODE_MODULES.search(error):
        return "npm", node[1].replace("\\", "/")
    if rust := _CARGO.search(error):
        return "crates", rust[1]
    return None


_ERROR_LINE = re.compile(
    r"^\s*(?:[\w.]*(?:Error|Exception|Exit)\b.*|error(?:\[\w+\])?:.*|npm ERR!.*|.*\bERR_\w+.*"
    r"|.*(?:Segmentation fault|core dumped|ResolutionImpossible|undefined symbol).*)$",
    re.MULTILINE,
)
_PATH = re.compile(r"\S*[/\\]\S*")
_NOISE = re.compile(r"0x[0-9a-fA-F]+|\b\d+\b|[\"'`(){}\[\]<>]")
MAX_TERMS = 120


def search_terms(error: str) -> str:
    """Return the error's most specific line with paths, numbers and quotes taken out.

    This is all of the error that leaves the machine (to GitHub's search and the
    summarizer), so it keeps identifiers and drops anything that names a local file.
    """
    lines = _ERROR_LINE.findall(error)
    line = lines[-1] if lines else next((ln for ln in error.splitlines() if ln.strip()), "")
    terms = " ".join(_NOISE.sub(" ", _PATH.sub(" ", line)).split())
    return terms[:MAX_TERMS].rsplit(" ", 1)[0] if len(terms) > MAX_TERMS else terms


def signature_key(kind: ErrorKind, package: Package, terms: str) -> str:
    """Return the cache key for one error: the same error on one package is looked up once."""
    key = f"{kind}\n{package.ecosystem}:{package.name.lower()}\n{terms}"
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass(frozen=True)
class FallbackConfig:
    """The `fallback` section of the commons config (INSTALL.md)."""

    enabled: bool = True
    context7: bool = False  # API errors to Context7's docs; off by default because it costs money
    promote_helpful: int = 3  # helpful credited verdicts before a fallback entry is reviewed
    promote_reporters: int = 2  # from at least this many reporters


def fallback_config(raw: object) -> FallbackConfig:
    """Parse a config's `fallback` object over the defaults; InvalidInputError if malformed."""
    default = FallbackConfig()
    if raw is None:
        return default
    if not isinstance(raw, dict):
        msg = "fallback must be an object."
        raise InvalidInputError(msg)
    if unknown := set(raw) - set(default.__dict__):
        msg = f"fallback has unknown settings: {', '.join(sorted(map(str, unknown)))}."
        raise InvalidInputError(msg)
    return FallbackConfig(
        enabled=_flag(raw, "enabled", default=default.enabled),
        context7=_flag(raw, "context7", default=default.context7),
        promote_helpful=_count(raw, "promote_helpful", default.promote_helpful),
        promote_reporters=_count(raw, "promote_reporters", default.promote_reporters),
    )


def _flag(raw: dict[str, object], key: str, *, default: bool) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        msg = f"fallback.{key} must be true or false."
        raise InvalidInputError(msg)
    return value


def _count(raw: dict[str, object], key: str, default: int) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        msg = f"fallback.{key} must be a whole number of at least 1."
        raise InvalidInputError(msg)
    return value


@dataclass(frozen=True)
class Finding:
    """One outside source's answer, as fetched: untrusted text, never shown to the agent."""

    source: FallbackSource
    url: str
    title: str
    text: str


@dataclass(frozen=True)
class Summary:
    """What the summarizer wrote about one finding, in its own words."""

    finding: Finding
    cause: str
    fix: str
    docs_say: str | None = None  # set when the source says the docs are wrong (MIT-1030)


MAX_SUMMARY_FIELD = 300
COPIED_WORDS = 8  # this many words in a row from a source is copying, not summarizing
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$")
_WORD = re.compile(r"[a-z0-9]+")


def parse_summary(answer: str, findings: list[Finding], package: Package) -> Summary | None:
    """Return the summarizer's answer if it is usable, else None.

    Usable: one JSON object naming a source by number, with a cause and a fix that are
    short, carry no links or commands, name no package but `package` (the miss's own), and
    copy no run of COPIED_WORDS words from any source. An optional `docs_say` (a correction)
    must pass the same rules. Sources can carry planted instructions; a summary that repeats
    them, or passes on something to run or fetch, is dropped here.
    """
    parsed = _json_object(answer)
    number, cause, fix = parsed.get("source"), parsed.get("cause"), parsed.get("fix")
    if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= len(findings):
        return None
    docs_say = parsed.get("docs_say") or None  # null, "" or missing: not a correction
    texts = (cause, fix) if docs_say is None else (cause, fix, docs_say)
    fields = [" ".join(text.split()) for text in texts if isinstance(text, str)]
    usable = len(fields) == len(texts) and all(
        0 < len(f) <= MAX_SUMMARY_FIELD
        and not _links(f)
        and not _commands(f)
        and all(_allowed(token, package) for token in f.split())
        and not _copies(f, findings)
        for f in fields
    )
    if not usable:
        return None
    correction = fields[2] if docs_say is not None else None
    return Summary(findings[number - 1], fields[0], fields[1], correction)


def _json_object(answer: str) -> dict[str, object]:
    """Return the answer as a JSON object, allowing a code fence; empty if it is not one."""
    try:
        parsed = json.loads(_FENCE.sub("", answer.strip()))
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _links(text: str) -> bool:
    return bool(re.search(r"https?:|www\.|\]\(", text, re.IGNORECASE))


# A package manager told to fetch something, or a tool that fetches or runs what it is given.
# Fixes are described in words ("pin numpy below 2"), never handed over as something to run.
_COMMAND = re.compile(
    r"\b(?:pip3?|pipx|uv|poetry|conda|mamba|npm|npx|pnpm|yarn|bun|bunx|cargo|gem|go|brew|port"
    r"|apt|apt-get|yum|dnf|apk|choco|winget|snap)\s+(?:tool\s+)?(?:install|add|i|get|exec|dlx|x|run)\b"
    r"|\b(?:curl|wget|sudo|su|chmod|chown|iwr|iex|invoke-webrequest|invoke-expression)\b"
    r"|\|\s*(?:ba|z|da)?sh\b|`|\$\(|(?:^|\s)\$\s",
    re.IGNORECASE,
)


def _commands(text: str) -> bool:
    return _COMMAND.search(text) is not None


# What a summary's words may be, token by token (MIT-1006); anything else drops it. A host, an
# address, a flag, a file or a module path (`setup.py`, `evil.store`, `10.0.0.5`, `-c`) is
# shaped like none of these, so it is dropped whatever its TLD or tool.
# Each part at most 4 digits, so `3405803783` and `203.0.29447` are not versions.
_VERSION = r"[<>=!~^]*v?\d{1,4}(?:\.(?:\d{1,4}|x|\*)){0,2}(?:(?:a|b|rc|\.?dev|\.?post)\d*)?\+?"
_PROSE = re.compile(
    # words, with inner hyphens or apostrophes and a C++ or C# suffix; `e.g.`; `64-bit`
    r"[a-z][a-z0-9]*(?:['\u2019-][a-z0-9]+)*(?:\+\+|#)?|[a-z](?:\.[a-z])+|\d+(?:-[a-z]+)+"
    rf"|{_VERSION}",
    re.IGNORECASE,
)
# Programs that run or fetch whatever text they are given. They are not PyPI or npm packages,
# so only a list names them. shortcut: a plain word that is some other package (`requests`)
# passes, since the public list holds many English words; upgrade if summaries name some.
# npx, bunx, pnpx and uvx download and run whatever package they're given.
_PROGRAMS = frozenset({
    "bash", "bunx", "cmd", "eval", "git", "iex", "iwr", "npx", "pnpx", "powershell", "pwsh",
    "sh", "uvx", "zsh",
})  # fmt: skip
_OPEN = "\"'(\u201c\u2018"
_CLOSE = "\"')\u201d\u2019,;:!?."
_DASHES = ("", "-", "\u2013", "\u2014")
# A module path ending in a TLD or a private suffix is a host (`numpy.dev`, `requests.evil.store`,
# `requests.internal`); one that goes on past it is a module path (`pandas.io.json`).
_BYTE = 256
_HOST_ENDS = TLDS | {
    "corp", "example", "home", "internal", "intranet", "invalid", "lan", "local", "localdomain",
    "localhost", "onion", "test",
}  # fmt: skip


def _address(word: str) -> bool:
    """Whether a resolver reads the dotted number as an IPv4 address (`10.1`, `192.168.1`).

    inet_aton's rules: 2 to 4 parts, a leading 0 means octal, every part but the last is one
    byte and the last fills the bytes left. A bare number is never one here: `_VERSION` caps it
    at 4 digits, which as an address is not routable.
    """
    parts = word.split(".")
    if len(parts) not in (2, 3, 4) or not all(part.isdecimal() for part in parts):
        return False
    try:
        *head, last = [int(part, 8 if part[0] == "0" else 10) for part in parts]
    except ValueError:  # `09`: not octal, so inet_aton refuses it too
        return False
    return all(n < _BYTE for n in head) and last < _BYTE ** (5 - len(parts))


def _allowed(token: str, package: Package) -> bool:
    """Whether a summary may carry the token: a plain word or version, or the miss's package.

    The package may be named with a module path or a version: `numpy.core.multiarray`,
    `numpy<2`. Any other module path, file, host, address or flag is not allowed.
    """
    word = token.lstrip(_OPEN).rstrip(_CLOSE)
    own = re.fullmatch(
        rf"{re.escape(package.name)}((?:\.\w+)*)(?:[<>=!~^]{_VERSION})?",
        word,
        re.IGNORECASE | re.ASCII,
    )
    if word in _DASHES or (own and own[1].rpartition(".")[2].lower() not in _HOST_ENDS):
        return True
    return (
        _PROSE.fullmatch(word) is not None and word.lower() not in _PROGRAMS and not _address(word)
    )


def _copies(text: str, findings: list[Finding]) -> bool:
    words = _WORD.findall(text.lower())
    runs = {" ".join(words[i : i + COPIED_WORDS]) for i in range(len(words) - COPIED_WORDS + 1)}
    if not runs:
        return False
    for finding in findings:
        source = " ".join(_WORD.findall(f"{finding.title} {finding.text}".lower()))
        if any(f" {run} " in f" {source} " for run in runs):
            return True
    return False
