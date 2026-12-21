"""What a Bash command changes besides its output: files and the environment (MIT-1033).

Recoveries count a failure as a new attempt only if something changed since the last one
(design note section 8). Agents often change code from Bash, and often fix things with no
code change at all, so the hooks read each Bash command for both:

- *Files it writes*: a writer's output redirection (`cat > f`, `echo x >> f`; a check's
  `pytest > out.log` or `| tee run.log` keeps a log, not code), `tee`, `sed -i`, `perl -i`,
  `cp` and `mv` (their destination), `patch`, `git apply|restore` and
  `git checkout -- <paths>`, and write calls (`open(p, "w")`, `.write_text(`,
  `writeFileSync(`) in a heredoc body or an interpreter's `-c`/`-e` code. Writes to
  `/dev/` and temp directories are not changes to the code.
- *Environment changes*: package installs and removals, `export`/`unset` and bare
  assignments, config commands, logins, IAM role bindings, service restarts, `chmod`/`chown`.
"""

import re
from collections.abc import Sequence
from itertools import pairwise

from commons.domain.retries import (
    heredoc_bodies,
    parse_command,
    past_launchers,
    program_name,
    shell_segments,
)

UNKNOWN_FILE = "<bash>"  # a file the command writes whose path is not among its words
_NOT_CODE = re.compile(r"(?:/private)?/(?:dev|tmp|var/folders)/|\$\{?TMPDIR\b")
# Inline code that writes a file: Python's open() in a write mode, pathlib, Node's fs.
_INLINE_WRITE = re.compile(
    r"""\bopen\([^)\n]*,\s*(?:mode\s*=\s*)?['"][rwxab+t]*[wxa]"""
    r"|\.write_(?:text|bytes)\(|\b(?:writeFileSync|appendFileSync|writeFile|appendFile)\("
)
_GIT_WRITES = frozenset({"apply", "checkout", "restore"})
_GIT_READ_ONLY = frozenset({"--check", "--stat", "--numstat", "--cached", "--staged"})
# Commands whose redirected output is content written on purpose, not a check's log.
_WRITERS = frozenset({"echo", "printf", "cat", ":", "true", "envsubst", "base64"}) | frozenset(
    {"sed", "awk", "sort", "uniq", "cut", "tr", "head", "tail", "jq"}
)
_INLINE_CODE = frozenset({"-c", "-e", "--eval"})  # the option before an interpreter's code
_INTERPRETERS = frozenset({"python", "python3", "node", "perl", "ruby", "bash", "sh", "zsh"})

# Program -> subcommands that install, remove or upgrade packages.
_PACKAGES = {
    "pip": {"install", "uninstall"},
    "uv": {"add", "remove", "sync"},
    "npm": {"install", "i", "ci", "add", "uninstall", "remove", "rm", "update", "upgrade"},
    "pnpm": {"install", "i", "add", "remove", "rm", "update", "up", "upgrade"},
    "yarn": {"install", "add", "remove", "upgrade", "up"},
    "bun": {"install", "i", "add", "remove", "update"},
    "brew": {"install", "uninstall", "reinstall", "upgrade", "link", "unlink"},
    "apt": {"install", "remove", "upgrade"},
    "apt-get": {"install", "remove", "upgrade"},
    "cargo": {"add", "install", "remove", "update"},
    "poetry": {"add", "install", "remove", "update", "lock"},
    "conda": {"install", "remove", "update"},
    "gem": {"install", "uninstall", "update"},
    "go": {"get", "install"},
}
# Program -> subcommand -> the next word that makes it a change ("" for any).
_CHANGES = {
    "git": {"config": ""},
    "gcloud": {
        "config": "set unset",
        "auth": "login activate-service-account application-default",
        "services": "enable",
    },
    "npm": {"config": "set delete", "login": ""},
    "pnpm": {"config": "set delete"},
    "yarn": {"config": "set delete"},
    "pip": {"config": "set unset"},
    "gh": {"auth": "login refresh switch setup-git", "config": "set"},
    "bw": {"unlock": "", "login": ""},
    "aws": {"configure": "", "sso": "login"},
    "az": {"login": ""},
    "kubectl": {"config": "use-context set-context set"},
    "docker": {
        "login": "",
        "context": "use",
        "restart": "",
        "start": "",
        "stop": "",
        "compose": "up down restart start stop",
    },
    "docker-compose": {"up": "", "down": "", "restart": "", "start": "", "stop": ""},
    "systemctl": {"start": "", "stop": "", "restart": "", "reload": "", "enable": ""},
    "brew": {"services": "start stop restart"},
    "launchctl": {"load": "", "unload": "", "kickstart": ""},
}
_GIT_CONFIG_WRITES = frozenset({"--unset", "--unset-all", "--add", "--replace-all"})
_ALWAYS = frozenset({"export", "unset", "chmod", "chown", "chgrp"})
_READ_ONLY = frozenset({"--get", "--get-all", "--get-regexp", "--list", "-l"})
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_PERL_IN_PLACE = re.compile(r"-[a-z0-9]*i")
_ROLE_BINDING = re.compile(r"(?:add|remove)-iam-policy-binding")


def written_files(command: str) -> list[str]:
    """Return the files the command writes, `UNKNOWN_FILE` for each it names no path for."""
    code = heredoc_bodies(command)
    found: list[str] = []
    checked = False  # whether a check feeds the pipeline so far
    for separator, raw, targets in shell_segments(command):
        words = list(past_launchers(raw))
        program = program_name(words[0]) if words else ""
        logged = checked and separator == "|"  # `pytest | tee run.log` keeps a log, not code
        checked = logged or _is_check(words)
        if not logged and (not words or program in _WRITERS):
            found += targets
        if words and not logged:
            found += _writes(program, words[1:])
        if program in _INTERPRETERS:
            code += [after for before, after in pairwise(words) if before in _INLINE_CODE]
    if any(_INLINE_WRITE.search(text) for text in code):
        found.append(UNKNOWN_FILE)
    return [path for path in found if path and not _NOT_CODE.match(path)]


def _is_check(words: list[str]) -> bool:
    """Whether the simple command is a check: it runs tests or fails only when something is."""
    parsed = parse_command(" ".join(words))
    return bool(parsed.programs) and not parsed.expected_to_fail


def _writes(program: str, arguments: list[str]) -> list[str]:
    positional = [word for word in arguments if not word.startswith("-")]
    if program == "tee":
        return positional
    if program in {"cp", "mv"}:
        return positional[-1:] if len(positional) > 1 else []
    unknown = {
        "sed": any(word.startswith(("-i", "--in-place")) for word in arguments),
        "perl": any(_PERL_IN_PLACE.match(word) for word in arguments),
        "patch": "--dry-run" not in arguments,
        "git": arguments[:1] != []
        and arguments[0] in _GIT_WRITES
        and not _GIT_READ_ONLY & set(arguments)
        and (arguments[0] != "checkout" or "--" in arguments),  # not a branch switch
    }
    return [UNKNOWN_FILE] if unknown.get(program) else []


def env_changes(command: str) -> list[str]:
    """Return the simple commands, as written, that change the environment later runs see."""
    changes = []
    for _, raw, _ in shell_segments(command):
        words = past_launchers(raw)
        assigns = bool(raw) and all(_ASSIGNMENT.match(word) for word in raw)  # `X=1` alone
        if assigns or (words and _changes_environment(words)):
            changes.append(" ".join(raw))
    return changes


def _changes_environment(words: Sequence[str]) -> bool:
    program, rest = program_name(words[0]), list(words[1:])
    if program == "uv" and rest[:1] == ["pip"]:  # `uv pip install`
        program, rest = "pip", rest[1:]
    if program in _ALWAYS or (program == "gcloud" and _ROLE_BINDING.search(" ".join(rest))):
        return True
    subcommand = rest[0] if rest else ""
    if (program, subcommand) == ("git", "config") and not _GIT_CONFIG_WRITES & set(rest):
        return len([word for word in rest[1:] if not word.startswith("-")]) > 1  # key and value
    then = _CHANGES.get(program, {}).get(subcommand)
    changes = subcommand in _PACKAGES.get(program, ()) or (
        then is not None and (not then or (rest[1:2] != [] and rest[1] in then.split()))
    )
    return changes and not _READ_ONLY & set(rest)
