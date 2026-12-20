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
from collections.abc import Sequence

from commons.domain.observations import command_tail, is_test_command
from commons.domain.retries import PLUMBING, command_segments, past_launchers, program_name

KEY_VERSION = 2  # bump when a change here gives an old command a different key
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
    if root is not None and root.count("/") < _SHORTEST_ROOT:  # `/`, `/Users`: paths name users
        root = None
    return " ".join(_normalized(chosen, root, secret))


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
    return f"<{kind}>"


def _relative(path: str, root: str | None) -> str:
    if root is None or not (path == root or path.startswith(root + "/")):
        return "<path>"
    return path[len(root) + 1 :] or "."
