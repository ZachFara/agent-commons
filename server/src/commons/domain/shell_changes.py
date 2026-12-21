"""What a Bash command changes besides its output: files and the environment (MIT-1033).

Recoveries count a failure as a new attempt only if something changed since the last one
(design note section 8). Agents often change code from Bash, and often fix things with no
code change at all, so the hooks read each Bash command for both:

- *Files it writes*: output redirections (`cat > f`, `>> f`), `tee`, `sed -i`, `perl -i`,
  `cp` and `mv` (their destination), `patch`, `git apply|checkout|restore|stash`, and write
  calls in inline code (`open(p, "w")`, `.write_text(`, `writeFileSync(`), which a heredoc or
  `-c` body holds. Writes to `/dev/` and temp directories are not changes to the code.
- *Environment changes*: package installs and removals, `export`/`unset` and bare
  assignments, config commands, logins, IAM role bindings, service restarts, `chmod`/`chown`.
"""

import re
from collections.abc import Sequence

from commons.domain.retries import past_launchers, program_name, shell_segments

UNKNOWN_FILE = "<bash>"  # a file the command writes whose path is not among its words
_NOT_CODE = re.compile(r"(?:/private)?/(?:dev|tmp|var/folders)/|\$\{?TMPDIR\b")
# Inline code that writes a file: Python's open() in a write mode, pathlib, Node's fs.
_INLINE_WRITE = re.compile(
    r"""\bopen\([^)\n]*,\s*(?:mode\s*=\s*)?['"][rwxab+t]*[wxa]"""
    r"|\.write_(?:text|bytes)\(|\b(?:writeFileSync|appendFileSync|writeFile|appendFile)\("
)
_GIT_WRITES = frozenset({"apply", "checkout", "restore", "stash"})
_GIT_READ_ONLY = frozenset({"--check", "--stat", "--numstat", "list", "show"})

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
_ALWAYS = frozenset({"export", "unset", "chmod", "chown", "chgrp"})
_READ_ONLY = frozenset({"--get", "--get-all", "--get-regexp", "--list", "-l"})
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
_PERL_IN_PLACE = re.compile(r"-[a-z0-9]*i")
_ROLE_BINDING = re.compile(r"(?:add|remove)-iam-policy-binding")


def written_files(command: str) -> list[str]:
    """Return the files the command writes, `UNKNOWN_FILE` for each it names no path for."""
    found = [UNKNOWN_FILE] if _INLINE_WRITE.search(command) else []
    for _, raw, targets in shell_segments(command):
        found += targets
        words = list(past_launchers(raw))
        if words:
            found += _writes(program_name(words[0]), words[1:])
    return [path for path in found if path and not _NOT_CODE.match(path)]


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
        and not _GIT_READ_ONLY & set(arguments),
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
    then = _CHANGES.get(program, {}).get(subcommand)
    changes = subcommand in _PACKAGES.get(program, ()) or (
        then is not None and (not then or (rest[1:2] != [] and rest[1] in then.split()))
    )
    return changes and not _READ_ONLY & set(rest)
