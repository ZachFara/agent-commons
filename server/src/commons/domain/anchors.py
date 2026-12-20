"""What an entry's fix points to: files, packages, commands and flags (DESIGN.md §3, MIT-949).

Attribution's event rule and diff check look for an entry's anchors in what the agent did
afterwards, and the edit and install push paths match them before an action. They come from
the fix's artifacts (`usage.fix_artifacts`, generic ones dropped as its rarity weighting
does), the install and build commands it names (as command keys), and the environment's
libraries the fix mentions.

Files are repo-relative: absolute and home paths say where someone's checkout was, not what
the fix touches, so they are left out.
"""

import re
from collections.abc import Iterable, Mapping

from commons.domain.commands import MAX_KEY_LENGTH, UNPARSED, command_key, cut_words
from commons.domain.usage import fix_artifacts, is_generic

Anchor = dict[str, str | None]  # kind: file, package, command or flag

# shortcut: `node.js`-style names read as files, and a listed program used as a noun in prose
# ("the docker image") reads as a command; refine when anchors show such noise.
# shortcut: a fixed list of programs whose name is never an English word; add one when an
# entry's command goes unanchored.
_PROGRAMS = (
    "pip|pip3|pipx|uv|uvx|poetry|conda|npm|npx|pnpm|yarn|cargo|rustup|brew|apt|apt-get|gem"
    "|bundle|docker|git|pytest|tox|nox|mvn|gradle|dotnet|composer"
)
_STOP_WORDS = "and|or|then|for|if|instead|to|before|after|on|in|with|from"
_COMMAND = re.compile(
    # tokens never end in "." or ":", so a command stops at the end of its sentence
    rf"(?<![\w/.-])(?:{_PROGRAMS})(?: +(?!(?:{_STOP_WORDS})\b)[^\s,;()`]*[^\s,;()`.:])+"
)
_INSTALLS = frozenset({"install", "add", "i"})
_VERB = 1  # in a command key's words: program, verb, then the packages an install names
_PACKAGE = re.compile(
    r"(?P<name>[a-z0-9][\w.-]*)(?:\[[\w,.-]+\])?"
    r"(?P<range>(?:(?:==|>=|<=|~=|!=|<|>|@)\s*[\w.*+-]+,?)*)"
)
_FILE_SUFFIXES = (
    "py|pyi|toml|cfg|ini|json|jsonc|yaml|yml|lock|txt|js|mjs|cjs|ts|tsx|jsx|rs|go|rb|java|kt|c|h"
    "|cc|cpp|hpp|cs|swift|sh|conf|xml|gradle|sql|env|properties"
)
_FILE = re.compile(
    rf"(?<![\w/.~$-])(?:[\w.-]+/)*(?:[\w-][\w.-]*\.(?:{_FILE_SUFFIXES})"
    r"|\.[a-z][\w.-]*rc|\.env|\.gitignore|Makefile|Dockerfile|Gemfile|Cargo\.lock)(?![\w/-])"
)
_CONFIG_KEY = re.compile(r"[a-z_][\w.-]*")


def entry_anchors(fix: str, environment: Mapping[str, object]) -> list[Anchor]:
    """Return the fix's anchors, sorted, each as {"kind", "value"} (packages add "range")."""
    anchors: dict[tuple[str, str], str | None] = {}
    for command in _COMMAND.finditer(fix):
        _add_command(anchors, command.group())
    for path in _FILE.finditer(fix):
        anchors.setdefault(("file", path.group().removeprefix("./")), None)
    for artifact in fix_artifacts(fix):
        if not is_generic(artifact):
            _add_artifact(anchors, artifact)
    for name in _mentioned_libraries(fix, environment):
        anchors.setdefault(("package", name), None)
    return [_anchor(kind, value, extra) for (kind, value), extra in sorted(anchors.items())]


def _anchor(kind: str, value: str, version_range: str | None) -> Anchor:
    anchor: Anchor = {"kind": kind, "value": value}
    if kind == "package":
        anchor["range"] = version_range
    return anchor


def _add_command(anchors: dict[tuple[str, str], str | None], command: str) -> None:
    key = cut_words(command_key(command), MAX_KEY_LENGTH)
    if key == UNPARSED:
        return
    anchors[("command", key)] = None
    words = key.split()
    if len(words) > _VERB and words[_VERB] in _INSTALLS:
        for word in words[_VERB + 1 :]:
            if not (word.startswith("-") or _FILE.fullmatch(word)):  # `-r requirements.txt`
                _add_package(anchors, word.lower())


def _add_artifact(anchors: dict[tuple[str, str], str | None], artifact: str) -> None:
    if artifact.startswith("-"):
        anchors[("flag", artifact.split("=", 1)[0])] = None
    elif not _add_package(anchors, artifact, ranged_only=True) and "=" in artifact:
        key, value = artifact.split("=", 1)
        if _CONFIG_KEY.fullmatch(key):
            anchors[("flag", key)] = None
        if value.startswith("-"):
            anchors[("flag", value.split("=", 1)[0])] = None


def _add_package(
    anchors: dict[tuple[str, str], str | None], text: str, *, ranged_only: bool = False
) -> bool:
    """Add `text` as a package if it is one; with `ranged_only`, only `name<op><version>`."""
    match = _PACKAGE.fullmatch(text)
    if match is None or (ranged_only and not match["range"]):
        return False
    version_range = match["range"].rstrip(",") or None
    if version_range or ("package", match["name"]) not in anchors:
        anchors[("package", match["name"])] = version_range
    return True


def _mentioned_libraries(fix: str, environment: Mapping[str, object]) -> Iterable[str]:
    libraries = environment.get("libraries")
    names = [n for n in libraries if isinstance(n, str)] if isinstance(libraries, dict) else []
    for name in names:
        if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", fix, re.IGNORECASE):
            yield name.lower()
