"""What leaves the machine about a Bash run, in each privacy mode (MIT-983).

A command key names hosts, user names and flag values, so only full_trace keeps it readable,
redacted. Every other mode keeps the program, its subcommand for programs that have them, and
a keyed hash of the whole key: enough to match retries of the same check within an install.
The agent's description and its hash are kept only in full_trace. Gating is idempotent, so the
hosted client and the server can both apply it.
"""

import re

from commons.domain.commands import MAX_KEY_LENGTH, UNPARSED, cut_words
from commons.domain.observations import MAX_COMMAND_LENGTH
from commons.domain.reporters import PrivacyDefault
from commons.privacy.keyed import keyed_hash
from commons.privacy.redaction import scrub

# Programs whose second word is a subcommand, never a host, database or user name.
_SUBCOMMANDS = frozenset(
    {"git", "npm", "pnpm", "yarn", "bun", "deno", "uv", "pip", "poetry", "pdm", "hatch"}
    | {"cargo", "go", "docker", "podman", "kubectl", "helm", "gh", "terraform", "dotnet"}
    | {"bundle", "rails", "mix", "swift", "flutter", "dart", "brew", "conda", "vitest"}
)
_ARGS = re.compile(r"<args:[0-9a-f]{16}>")
# Program-shaped: a short name (scrub's placeholders included); anything else leaves as a hash.
_PROGRAM = re.compile(r"[\w.+<>-]{1,40}")
_SUBCOMMAND = re.compile(r"[a-z][a-z0-9-]{0,31}")
_OLD_DIGEST = re.compile(r"<str:[0-9a-f]{8}>")  # key version 1: an unkeyed sha256 of the text
_DESCRIPTION = ("description", "description_sha256")


def shared_command_run(
    run: dict[str, object], mode: PrivacyDefault, secret: bytes
) -> dict[str, object]:
    """Return the command run as this privacy mode keeps it; `secret` keys the hash."""
    key = str(run["key"])
    if mode == "full_trace":
        shared = dict(run)
        if run.get("key_version") == 1:
            key = _OLD_DIGEST.sub("<str>", key)
        shared["key"] = cut_words(scrub(key), MAX_KEY_LENGTH)
        if isinstance(description := run.get("description"), str):
            shared["description"] = cut_words(scrub(description), MAX_COMMAND_LENGTH)
        return shared
    shared = {k: v for k, v in run.items() if k not in _DESCRIPTION}
    shared["key"] = _gated(key, secret)
    return shared


def _gated(key: str, secret: bytes) -> str:
    *head, last = key.split() or [""]
    if key == UNPARSED or (_ARGS.fullmatch(last) and key == " ".join([*_kept(head), last])):
        return key  # already gated: exactly what this function makes of its kept words
    return " ".join([*_kept(key.split()), f"<args:{keyed_hash(key, secret)[:16]}>"])


def program_words(key: str) -> str:
    """Return a command key's program, and its subcommand if it has them; "" if not program-shaped.

    What a hosted install cue sends outside full_trace (MIT-1007).
    """
    return " ".join(_kept(key.split()))


def _kept(words: list[str]) -> list[str]:
    """Return the program, and its subcommand if it has them, scrubbed; none if not program-shaped.

    The patterns bound their length, so the kept words need no cut.
    """
    subcommand = len(words) > 1 and words[0] in _SUBCOMMANDS and _SUBCOMMAND.fullmatch(words[1])
    kept = scrub(" ".join(words[:2] if subcommand else words[:1])).split()
    return kept if kept and _PROGRAM.fullmatch(kept[0]) else []
