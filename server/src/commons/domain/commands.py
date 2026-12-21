"""A Bash command's normalized key: retries of "the same thing" share one (MIT-942).

Matching attempts to the same check (the design note's section 8) starts here. The key is the
command's main simple command: the last one that runs tests, else the last one that does work,
past `cd`, `VAR=value`, wrappers (`sudo`, `timeout 60`, `nice`), runners (`uv run`, `npx`,
`python -m`) and pipes into `tail`, `grep` and the like. Output-only flags go; absolute paths
become repo-relative under the project, else `<path>`; temp paths, ports, URLs' ports, hashes,
UUIDs and timestamps become placeholders; quoted text with spaces becomes `<str:` and 8 hex
characters of its HMAC under this install's secret. Credentials (`--password x`, `-u user:pass`,
`mysql -p<value>`, `sshpass -p`, `PGPASSWORD=`, a URL's `user:pass@`) become placeholders before
anything else reads them (MIT-983). Program, subcommand and targets (test files and node ids,
package names, make targets, `-k` expressions) stay.

`cd /Users/z/app && NODE_ENV=test npm run build 2>&1 | tail -50` gives `npm run build`.

Every Bash hook runs this, so it stays linear in the command's length.
"""

import hmac
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache

from commons.domain.observations import (
    INSTALL,
    command_tail,
    is_test_command,
    summary_exit_code,
    summary_lines,
)
from commons.domain.retries import (
    _HEREDOC,
    PLUMBING,
    Program,
    command_segments,
    is_inspection,
    parse_command,
    past_launchers,
    program_name,
    program_of,
    simple_commands,
    without_heredocs,
)

KEY_VERSION = 3  # bump when a change here gives an old command a different key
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
_URL_USER = re.compile(r"//[^/@]*@")

_CREDENTIAL_NAME = r"[\w-]*(?:password|passwd|pass|pwd|token|secret|api[-_]?key|credentials?)"
_SECRET_FLAG = re.compile(rf"(?i)--{_CREDENTIAL_NAME}")  # its value is the next word
_SECRET_ASSIGNMENT = re.compile(rf"(?i)(?:--)?{_CREDENTIAL_NAME}=(?=.)")  # --token=x, PGPASSWORD=x
_USER_FLAGS = frozenset({"-u", "--user"})  # curl's `-u user:pass`
_ATTACHED_PASSWORD = frozenset({"mysql", "mysqldump", "mysqladmin", "mariadb", "sshpass"})
_SHORTEST_ROOT = 2  # path parts: a project root shallower than `/Users/name` is no project
_LAST_WORD = re.compile(r"\S*\Z")
# Interpreters that read a heredoc as their script.
_READS_SCRIPT = frozenset(
    {"python", "node", "ruby", "perl", "bash", "sh", "zsh", "tsx", "deno", "bun"}
)


def command_key(
    command: str,
    project_dir: str | None = None,
    extra_patterns: Sequence[str] = (),
    secret: bytes = b"",
) -> str:
    """Return the command's key; paths under `project_dir` become relative to it.

    `extra_patterns` are the configured test runners, so the key names the command whose
    result `is_test` and the exit code describe. `secret` keys the digests of quoted text, so
    a guess at it can't be confirmed without the secret. The key is unbounded: scrub it, then
    `cut_words` it.
    """
    chosen = _main_command(command, extra_patterns)
    if chosen is None:
        return UNPARSED
    root = project_dir.rstrip("/") if project_dir else None
    if root is not None and root.count("/") < _SHORTEST_ROOT:  # `/`, `/Users`: paths name users
        root = None
    words = chosen[1]
    if "<<" in command and words and program_name(words[0]) in _READS_SCRIPT:
        words = [*words, *_scripts_fed_to(command, words[0])]  # `python3 - <<EOF`
    return " ".join(_normalized(words, root, secret))


def _scripts_fed_to(command: str, program: str) -> list[str]:
    """Return the heredocs on the program's own line: the script it runs, as one word each.

    A word with a newline keys as `<str:` and its digest, so two scripts key apart.
    """
    found = []
    for match in _HEREDOC.finditer(command):
        start = command.rfind("\n", 0, match.start()) + 1
        line = command[start : command.find("\n", match.start())]  # its `<<` line
        if program in line.split():
            found.append(match.group())
    return found


def command_setup(command: str, extra_patterns: Sequence[str] = ()) -> str:
    """Return what a retry can change that its key leaves out (MIT-1033).

    That is the main command's launchers and `VAR=value` words and its program as written
    (`/opt/pg17/bin/pg_restore`): `BW_SESSION=x bw list items` after `bw list items` is the
    same check, changed. A `cd` before it is noise (design note section 8). Callers hash it:
    assignments can hold secrets.
    """
    chosen, launched = _main_command(command, extra_patterns) or ([], [])
    return " ".join(chosen[: len(chosen) - len(launched)] + launched[:1])


def command_target(key: str) -> str | None:
    """Return what a check's changed versions share: its key without options; None if no check.

    `curl -sL <url>` changes `curl -s <url>`; `kubectl get svc` is not `kubectl get pods`.
    shortcut: an option's value stays (`-n prod` and `-n dev` differ), which errs toward two
    checks.
    """
    if not parse_command(key).programs:
        return None
    return " ".join(word for word in key.split() if not word.startswith("-"))


def _main_command(
    command: str, extra_patterns: Sequence[str]
) -> tuple[list[str], list[str]] | None:
    """Return the words of the command's main simple command, as written and past its launchers.

    None if the command doesn't parse.
    """
    found = _main_segment(command, tuple(extra_patterns))
    return None if found is None else found[0]


@lru_cache(maxsize=4)  # a hook asks for the key, the setup and the exit code of one command
def _main_segment(
    command: str, extra_patterns: tuple[str, ...]
) -> tuple[tuple[list[str], list[str]], int, list[tuple[str, list[str]]]] | None:
    """Return the main command's words (as written, past launchers), its index and the segments.

    Heredoc bodies go before the command is cut to its tail, so a long one never leaves an
    unbalanced quote behind (MIT-1040).
    """
    segments = command_segments(command_tail(without_heredocs(command)))
    if not segments:
        return None
    candidates = [  # (index, as written, past its launchers)
        (index, raw, words)
        for index, (separator, raw) in enumerate(segments)
        if (words := list(past_launchers(raw)))
        and not (separator == "|" and program_name(words[0]) in _FILTERS)
    ]
    working = [
        found
        for found in candidates
        if program_name(found[2][0]) not in PLUMBING
        and not is_inspection(program_of(found[2]) or Program(""))
    ]
    tests = [found for found in working if is_test_command(" ".join(found[2]), extra_patterns)]
    index, raw, words = (tests or working or candidates or [(0, [], [])])[-1]
    return (raw, words), index, segments


# Separators after a command that let another command decide the call's exit code.
_MASKING = frozenset({"|", "||", ";", "\n"})
_PIPEFAIL = re.compile(r"\bset\s+(?:-[a-z]+\s+)*-[a-z]*o\s+pipefail\b")
# Failure lines no error signature reads: the program never ran, or a build tool's step failed.
_SHELL_FAILURE = re.compile(
    r'command not found|command "[^"]+" not found|ERR_PNPM_\w+|^make: \*\*\* .*Error \d+$'
    r"|^npm ERR!|^npm error\b|^error Command failed\b|ELIFECYCLE|\bFound [1-9]\d* errors?\b"
    r"|^✖ [1-9]\d* problems?\b",  # eslint
    re.IGNORECASE | re.MULTILINE,
)
# A command after the check that makes the call exit 0 whatever the check did.
_WEAKENERS = frozenset(
    {("||", "true"), ("||", "/bin/true"), ("||", ":"), ("||", "exit 0")}
    | {(";", "true"), (";", "/bin/true"), (";", ":"), (";", "exit 0")}
)
_LOOP_HEADS = frozenset({"for", "while", "until", "select"})
# Steps before a check that don't fail, or that say so when they do (`cd`, `mkdir`).
_NEVER_FAIL = frozenset({"cd", "mkdir", "set", "export", "unset", "echo", "sleep", "true"})
# zsh `(eval):cd:1: no such file…`, bash `bash: line 0: cd: /x: No such file…`, `mkdir: x: …`
_STEP_FAILED = re.compile(r"(?:^|[:\s])(?:cd|mkdir):(?:\d+:)?\s", re.MULTILINE)
_SHELLS = frozenset({"bash", "sh", "zsh"})


def check_exit_code(
    command: str,
    exit_code: int | None,
    output: str,
    extra_patterns: Sequence[str] = (),
    *,
    has_error: Callable[[str], bool],
) -> int | None:
    """Return the exit code of the call's check, its main command; None if unknown (MIT-1040).

    `has_error` says whether text shows an error signature. A Bash call often runs more than its
    check: a step before it (`sed -i ... && pytest`), a pipe or command after it (`| tail`,
    `; git status`, `|| echo failed`). So:

    - A call with `|| true`, `; exit 0` or the like after its check is no check: it can't fail.
      Nor is a negated one (`! grep -q x`), whose 0 is its program's failure.
    - A check started in the background (`&`) is its runner summary, if any, else unknown.
    - Behind a masking pipe or command, a test run is its runner summary; any check fails if
      the output shows an error or a shell failure line, else it is unknown: the 0 is another
      command's.
    - A failure after another step, with none of the check's own output (a test run's
      summary, another command's error), is unknown: that step may be what failed.
    """
    found = _main_segment(command, tuple(extra_patterns))
    if (
        exit_code is None
        or found is None
        or _cannot_fail(found[0][0], found[2][found[1] + 1 :])
        or (found[1] > 0 and _STEP_FAILED.search(output) is not None)  # the check never ran
    ):
        return None
    (_, words), index, segments = found
    later = segments[index + 1 :]
    is_test = is_test_command(" ".join(words), extra_patterns)
    looped = any(rest[:1] and rest[0] in _LOOP_HEADS for _, rest in segments[:index])
    summary = (
        _test_summary(output, segments, extra_patterns, has_error, looped=looped)
        if is_test
        else None
    )
    background = bool(later) and later[0][0] == "&"  # only a runner summary tells
    error_seen = not background and (has_error(output) or _SHELL_FAILURE.search(output) is not None)
    if background or _masked(command, words, later):
        return summary if summary is not None else (exit_code or 1) if error_seen else None
    if exit_code == 0:  # nothing after the check: its own 0, but a loop's is its last pass's
        return summary if looped and summary is not None else 0
    stepped_first = any(rest[:1] and rest[0] not in _NEVER_FAIL for _, rest in segments[:index])
    own_output = summary is not None if is_test else error_seen  # a test run's is its summary
    return None if stepped_first and not own_output else exit_code


def _cannot_fail(raw: list[str], later: list[tuple[str, list[str]]]) -> bool:
    """Whether the call exits 0 whatever its check did (`|| true`), or negates it (`! grep`)."""
    return raw[:1] == ["!"] or any((sep, " ".join(rest)) in _WEAKENERS for sep, rest in later)


def _masked(command: str, words: list[str], later: list[tuple[str, list[str]]]) -> bool:
    """Whether a command after the check decides the call's exit code."""
    after = {separator for separator, _ in later}
    if _PIPEFAIL.search(command):
        after.discard("|")
    if program_name(words[0]) in _SHELLS and "-c" in words and any("|" in w for w in words):
        after.add("|")  # `bash -c 'make | tail'`
    return bool(after & _MASKING)


def _test_summary(
    output: str,
    segments: list[tuple[str, list[str]]],
    extra_patterns: Sequence[str],
    has_error: Callable[[str], bool],
    *,
    looped: bool,
) -> int | None:
    """Return the exit code the main test run's summary reports; None if it shows none.

    With several runs in a call (`pytest a; pytest b`) the last summary is the main run's, if
    each run printed one. In a loop any failure is the check's. Either way an error after the
    last passing summary is a later run's failure.
    """
    runs = sum(is_test_command(" ".join(rest), extra_patterns) for _, rest in segments)
    found = summary_lines(output)
    passed_end = max((end for end, code in found if code == 0), default=0)
    if (runs > 1 or looped) and passed_end and has_error(output[passed_end:]):
        return 1
    if runs > 1 and not looped and len(found) < runs:
        return None
    if runs > 1 and not looped:
        return found[-1][1]
    return summary_exit_code(output)


def cut_words(text: str, limit: int) -> str:
    """Cut `text` to `limit` characters, dropping a word the cut splits.

    Scrub before cutting: a secret cut in two no longer matches its redaction pattern.
    """
    if len(text) <= limit:
        return text
    head = text[:limit]
    return (head if text[limit].isspace() else _LAST_WORD.sub("", head)).rstrip()


def _normalized(words: list[str], root: str | None, secret: bytes) -> list[str]:
    kept: list[str] = []
    program = program_name(words[0]) if words else ""
    for index, word in enumerate(words):
        if word in _OUTPUT_FLAGS or word.startswith(_OUTPUT_OPTIONS):
            continue
        if index == 0:
            kept.append(program)
        elif (credential := _credential(program, kept[-1] if kept else "", word)) is not None:
            kept.append(credential)
        elif any(space in word for space in " \t\n"):  # quoted text: a message or inline code
            # A digest keeps `-k 'a or b'` apart from `-k 'not slow'` without storing the text.
            kept.append(f"<str:{hmac.new(secret, word.encode(), 'sha256').hexdigest()[:8]}>")
        elif kept and kept[-1] == _PORT_OPTION and word.isdigit():
            kept.append("<port>")
        else:
            kept.append(_PLACEHOLDERS.sub(lambda match: _placeholder(match, root), word))
    return kept


def _credential(program: str, previous: str, word: str) -> str | None:
    """Return the placeholder for a word that is a credential, else None."""
    is_value = previous.startswith("-") and not word.startswith("-")
    found = None
    if is_value and (_SECRET_FLAG.fullmatch(previous) or (program, previous) == ("sshpass", "-p")):
        found = "<secret>"
    elif is_value and previous in _USER_FLAGS and ":" in word:
        found = "<credentials>"
    elif word.startswith("--user=") and ":" in word:
        found = "--user=<credentials>"
    elif assignment := _SECRET_ASSIGNMENT.match(word):
        found = assignment.group() + "<secret>"
    elif program in _ATTACHED_PASSWORD and word.startswith("-p") and len(word) > len("-p"):
        found = "-p<secret>"
    return found


def _placeholder(match: re.Match[str], root: str | None) -> str:
    kind, text = match.lastgroup, match.group()
    if kind == "url":
        return _URL_PORT.sub(":<port>", _URL_USER.sub("//<credentials>@", text))
    if kind == "path":
        return _relative(text, root)
    if kind == "tmp":  # `node <tmp>/probe.mjs` is not `node <tmp>/shot.mjs` (MIT-1040)
        name = text.rstrip("/").rpartition("/")[2]
        return f"<tmp>/{name}" if "." in name else "<tmp>"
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
        # Unkeyed digests, like the entry anchors this key is matched against.
        words = _normalized(list(past_launchers(raw)), root, b"")
        key = " ".join(words)  # uncut: callers scrub it whole, then cut (MIT-983)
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


MAX_SCOPES = 20  # test targets a run sends scopes for
MAX_SCOPE_DEPTH = 64  # a target's ancestors, both with and without a test selection
SHORT_HASH = 16  # hex digits of a keyed hash sent for a scope or a command's setup


# Test runners whose next word is a subcommand (`npm test`, `cargo test`, `go test`).
_RUNNER_SUBCOMMANDS = frozenset({"npm", "pnpm", "yarn", "bun", "cargo", "go", "dotnet", "deno"})
# Test runner options that take a value; those in _SELECTING choose which tests run.
_TEST_VALUED = frozenset(
    {"-p", "-c", "-o", "-n", "-W", "--rootdir", "--maxfail", "--durations", "--tb", "-timeout"}
    | {"-C"}  # a package manager's directory, put last in the key (MIT-1040)
)
# Options known to run every test the targets name. Any other option may exclude tests or
# run none (`--deselect`, `-k "not x"`, `cargo test -- --skip x`, `--testPathIgnorePatterns`,
# `--collect-only`, `--version`), so a run with one covers nothing.
_KEEPS_COVERAGE = frozenset(
    {"--", "-x", "--exitfirst", "-s", "--capture", "--verbose", "--quiet", "--no-header"}
    | {"--no-summary", "-l", "--showlocals", "--color", "--strict-markers", "--disable-warnings"}
    | {"--import-mode", "--no-cov", "--runInBand", "-i", "--ci", "--bail", "--no-cache"}
    | {"--forceExit", "--detectOpenHandles", "--watchAll", "--reporter", "--release", "--locked"}
    | {"--frozen", "--all-features", "--workspace", "--nocapture", "--no-fail-fast", "-race"}
    | {"-count", "-cover", "-failfast", "--maxWorkers", "--minWorkers"}
)
# Combined flags (`-xvs`), a short option's attached value (`-n0`), pytest's `-rA`, `--cov-report`.
_KEEPS_COVERAGE_FORMS = re.compile(r"-[xsvql]+|-[pcnoW]\S+|-r[fEsxXpPaAN]+|--cov(?:-\w+)?")
_SELECTING = frozenset({"-t"})
_SELECTING_FLAGS = frozenset({"--lf", "--last-failed", "--sw", "--stepwise", "--only-changed"})
_TARGET_PARTS = re.compile(r"/|::")


def target_scopes(key: str) -> list[list[str]]:
    """Return each target of a test command's key with its ancestors, itself last.

    Each scope names the runner and the options that select tests, so `pytest tests` covers
    `pytest tests/test_a.py::test_x` but not `jest -t slow tests/a.test.js`. A run with an
    option not known to keep every test (`_KEEPS_COVERAGE`) has none: it may exclude some.
    A run with no target has one scope, the runner's whole suite; a run that selects tests by
    option also lists its targets' scopes without the selection, which a run without one
    covers (MIT-1033).
    shortcut: targets are path prefixes; `go test ./...` and `cargo test name` filters cover
    only themselves until logs show they matter.
    """
    words = key.split()
    head = 1 + (words[:1] != [] and words[0] in _RUNNER_SUBCOMMANDS)
    head += head > 1 and words[1:2] == ["run"]  # `npm run test`
    runner, selection, targets = " ".join(words[:head]), [], []
    rest = iter(words[head:])
    for word in rest:
        if word in _SELECTING or word.split("=")[0] in _SELECTING_FLAGS:
            selection += [word, *([] if word in _SELECTING_FLAGS else [next(rest, "")])]
        elif word in _TEST_VALUED:
            next(rest, "")
        elif not word.startswith("-"):
            targets.append(word.removeprefix("./").rstrip("/"))
        elif not _keeps_coverage(word):
            return []
    selected = " ".join(selection)
    return [
        [
            *(_ancestors(runner, "", target) if selected else []),
            *_ancestors(runner, selected, target),
        ]
        for target in targets or [""]
    ]


def _keeps_coverage(option: str) -> bool:
    name = option.split("=", maxsplit=1)[0]
    return (
        name in _KEEPS_COVERAGE
        or name in _TEST_VALUED
        or bool(_KEEPS_COVERAGE_FORMS.fullmatch(name))
    )


def _ancestors(runner: str, selection: str, target: str) -> list[str]:
    parts = _TARGET_PARTS.split(target) if target else []
    seps = _TARGET_PARTS.findall(target)
    ancestors = [""]
    for index, part in enumerate(parts):
        ancestors.append(ancestors[-1] + (seps[index - 1] if index else "") + part)
    return [f"{runner}\0{selection}\0{ancestor}" for ancestor in ancestors]
