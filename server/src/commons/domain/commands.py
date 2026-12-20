"""A Bash command's normalized key: retries of "the same thing" share one (MIT-942).

Matching attempts to the same check (the design note's section 8) starts here. The key is the
command's main simple command: the last one that runs tests, else the last one that does work,
past `cd`, `VAR=value`, wrappers (`sudo`, `timeout 60`, `nice`), runners (`uv run`, `npx`,
`python -m`) and pipes into `tail`, `grep` and the like. Output-only flags go; absolute paths
become repo-relative under the project, else `<path>`; temp paths, ports, URLs' ports, hashes,
UUIDs and timestamps become placeholders; quoted text with spaces becomes `<str:` and 8 hex
characters of its sha256. Program, subcommand and targets (test files and node ids, package
names, make targets, `-k` expressions) stay.

`cd /Users/z/app && NODE_ENV=test npm run build 2>&1 | tail -50` gives `npm run build`.

Every Bash hook runs this, so it stays linear in the command's length.
"""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass

from commons.domain.observations import INSTALL, command_tail, is_test_command
from commons.domain.retries import (
    PLUMBING,
    command_segments,
    past_launchers,
    program_name,
    simple_commands,
)

KEY_VERSION = 1  # bump when a change here gives an old command a different key
MAX_KEY_LENGTH = 500
UNPARSED = "<unparsed>"  # an unbalanced quote: no key can be told apart safely

# Programs that only reshape another command's output when they follow a pipe.
_FILTERS = PLUMBING | {"grep", "egrep", "fgrep", "rg", "less", "more", "jq", "column", "nl"}
# shortcut: `grep -v` inverts rather than prints more; fine while keys only match retries.
_OUTPUT_FLAGS = frozenset(
    {"-v", "-vv", "-vvv", "-q", "-qq", "-qqq", "--verbose", "--quiet", "--silent"}
    | {"--no-color", "--no-colour"}
)
_OUTPUT_OPTIONS = ("--color=", "--colour=", "--tb=")
_PORT_OPTION = "--port"

_PLACEHOLDERS = re.compile(
    r"(?P<url>\b[a-z][a-z0-9+.-]*://[^\s/]*)"
    r"|(?P<tmp>(?:/private)?/(?:tmp|var/folders)(?:/[\w.@+%~-]*)*|\$\{?TMPDIR\}?(?:/[\w.@+%~-]*)*)"
    r"|(?P<path>(?<![\w.~/$-])(?:~|\$\{?HOME\}?)?/[\w.@+%~-]+(?:/[\w.@+%~-]*)*)"
    r"|(?P<uuid>(?i:\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b))"
    r"|(?P<time>\b\d{4}-\d{2}-\d{2}(?:[T_ ]\d{2}[:-]?\d{2}(?:[:-]?\d{2}(?:\.\d+)?)?"
    r"(?:Z|[+-]\d{2}:?\d{2})?)?\b|\b1\d{9}(?:\d{3})?\b)"
    r"|(?P<hash>\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}\b)"
    r"|(?P<port>(?<=:)\d{2,5}\b|\b\d{2,5}(?=:\d{2,5}\b)|(?<=--port=)\d+)"
)
_URL_PORT = re.compile(r":\d{1,5}$")


def command_key(
    command: str, project_dir: str | None = None, extra_patterns: Sequence[str] = ()
) -> str:
    """Return the command's key; paths under `project_dir` become relative to it.

    `extra_patterns` are the configured test runners, so the key names the command whose
    result `is_test` and the exit code describe.
    """
    segments = command_segments(command_tail(command))
    if not segments:
        return UNPARSED
    candidates = [
        words
        for separator, raw in segments
        if (words := list(past_launchers(raw)))
        and not (separator == "|" and program_name(words[0]) in _FILTERS)
    ]
    working = [words for words in candidates if program_name(words[0]) not in PLUMBING]
    tests = [words for words in working if is_test_command(" ".join(words), extra_patterns)]
    chosen = (tests or working or candidates or [[]])[-1]
    root = project_dir.rstrip("/") if project_dir else None
    return " ".join(_normalized(chosen, root))[:MAX_KEY_LENGTH]


def _normalized(words: list[str], root: str | None) -> list[str]:
    kept: list[str] = []
    for index, word in enumerate(words):
        if word in _OUTPUT_FLAGS or word.startswith(_OUTPUT_OPTIONS):
            continue
        if index == 0:
            kept.append(program_name(word))
        elif any(space in word for space in " \t\n"):  # quoted text: a message or inline code
            # A digest keeps `-k 'a or b'` apart from `-k 'not slow'` without storing the text.
            kept.append(f"<str:{hashlib.sha256(word.encode()).hexdigest()[:8]}>")
        elif kept and kept[-1] == _PORT_OPTION and word.isdigit():
            kept.append("<port>")
        else:
            kept.append(_PLACEHOLDERS.sub(lambda match: _placeholder(match, root), word))
    return kept


def _placeholder(match: re.Match[str], root: str | None) -> str:
    kind, text = match.lastgroup, match.group()
    if kind == "url":
        return _URL_PORT.sub(":<port>", text)
    if kind == "path":
        return _relative(text, root)
    return f"<{kind}>"


def _relative(path: str, root: str | None) -> str:
    if root is None or not (path == root or path.startswith(root + "/")):
        return "<path>"
    return path[len(root) + 1 :] or "."


# Builds and lockfile installs a known gotcha can be about (the design note's section 14).
_BUILD = re.compile(
    r"(?:(?:npm|pnpm|yarn|bun) (?:run )?build|cargo build|go build|uv sync|npm ci"
    r"|docker (?:buildx )?build|(?:pnpm|yarn|bun|poetry|bundle) install|make)\b"
)
# shortcut: one set of options that take a value across package managers, plus the flags one
# manager spells as a plain flag (`-E` is --save-exact in the JS managers, pnpm's `-w` is
# --workspace-root and `-r` --recursive); add one when a cue misses.
_VALUED = frozenset(
    {"-w", "--workspace", "--prefix", "--registry", "--tag", "--filter", "-F", "--dir", "-C"}
    | {"--cwd", "-r", "--requirement", "--requirements", "-c", "--constraint", "-e"}
    | {"--editable", "-i", "--index", "--index-url", "--extra-index-url", "-t", "--target"}
    | {"--python", "-p", "--group", "-G", "--optional", "--package", "--directory"}
    | {"--project", "--features", "--version", "--git", "--path", "--source", "-E", "--extras"}
)
_FLAGS = {
    "npm": frozenset({"-E"}),
    "yarn": frozenset({"-E"}),
    "bun": frozenset({"-E"}),
    "pnpm": frozenset({"-E", "-w", "-r"}),
}
_PACKAGE_NAME = re.compile(r"@?[a-z0-9][\w.+-]*(?:/[\w.+-]+)*", re.IGNORECASE)
# pip, uv and apt: `name[extras]==1.2`, `name>=1`, `pkg=1.2`.
_REQUIREMENT = re.compile(r"(?P<name>[\w.+-]+)(?:\[[^\]]*\])?(?P<spec>(?:[=<>!~]=?=?\S*)?)")
_NOT_A_PACKAGE = re.compile(r"^[./~<]|://|\.(?:txt|whl|zip|tar\.gz|tgz|toml|json)$")


@dataclass(frozen=True)
class PlannedInstall:
    """An install or build a Bash command is about to run (MIT-952)."""

    key: str  # its command key
    packages: dict[str, str]  # the names it installs, each with its requested version or ""


def planned_install(command: str, project_dir: str | None = None) -> PlannedInstall | None:
    """Return the last install or build the command runs; None if it runs neither.

    shortcut: a compound command is cued by its last install or build only; cue each one if
    logs show `npm i a && npm i b` often.
    """
    root = project_dir.rstrip("/") if project_dir else None
    for raw in reversed(simple_commands(command_tail(command))):
        words = _normalized(list(past_launchers(raw)), root)
        key = " ".join(words)[:MAX_KEY_LENGTH]
        if not words or is_test_command(key):
            continue
        program = words[0]
        rest = _past_options(words[1:], _VALUED - _FLAGS.get(program, frozenset()))
        if program == "yarn" and rest[:1] == ["workspace"]:  # yarn workspace <name> add x
            rest = rest[2:]
        if install := INSTALL.match(" ".join([program, *rest])):
            verb_words = len(install.group().split())
            return PlannedInstall(key, _packages(rest[verb_words - 1 :], program))
        if _BUILD.match(key):
            return PlannedInstall(key, {})
    return None


def _past_options(words: list[str], valued: frozenset[str]) -> list[str]:
    index = 0
    while index < len(words) and words[index].startswith("-"):
        index += 2 if words[index] in valued else 1
    return words[index:]


def _packages(arguments: list[str], program: str) -> dict[str, str]:
    """Return the packages among an install's arguments, past options and their values."""
    valued = _VALUED - _FLAGS.get(program, frozenset())
    packages: dict[str, str] = {}
    skip = False
    for word in arguments:
        if skip or word.startswith("-"):
            skip = not skip and word in valued
            continue
        if found := _package(word):
            packages[found[0]] = found[1]
    return packages


def _package(word: str) -> tuple[str, str] | None:
    """Return a package argument's name and requested version: `x@1.2`, `x==1.2`, `x`."""
    if _NOT_A_PACKAGE.search(word):  # paths, URLs, files, the key's placeholders
        return None
    name, at, version = word[1:].partition("@")  # npm, cargo and go; `@scope/name` keeps its @
    name = word[0] + name
    if not at and (requirement := _REQUIREMENT.fullmatch(word)):
        name, version = requirement["name"], re.sub(r"^={1,3}", "", requirement["spec"])
    if not _PACKAGE_NAME.fullmatch(name):
        return None
    return name.lower(), version
