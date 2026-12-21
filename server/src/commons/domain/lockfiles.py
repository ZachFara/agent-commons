"""Installed library versions from a repo's lockfiles (MIT-951): parsing only, no I/O.

The failure push path compares them with an entry's versions, so a fix for another major
version is never pushed.
"""

import json
import re
import tomllib
from collections.abc import Callable
from fnmatch import fnmatch

# What the hook reads, in the repo's root; requirements files by pattern.
LOCKFILES = (
    "uv.lock",
    "poetry.lock",
    "Cargo.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "go.sum",
    "requirements*.txt",
)

_REQUIREMENT = re.compile(r"^\s*([A-Za-z0-9][\w.-]*)\s*(?:\[[^\]]*\])?\s*===?\s*([^\s;#\\]+)")
# `  /name@1.2.3:`, `  '@scope/name@1.2.3(peer@1)':` (pnpm 6+) or `  /name/1.2.3:` (pnpm 5)
_PNPM = re.compile(r"^  ['\"]?/?((?:@[^/@\s'\"]+/)?[^/@\s'\"]+)[@/](\d[^\s:'\"(]*)", re.MULTILINE)


def is_lockfile(name: str) -> bool:
    """Whether a file with this name is one the hook reads."""
    return any(fnmatch(name, pattern) for pattern in LOCKFILES)


def parse_lockfile(name: str, text: str) -> dict[str, str]:
    """Return {library: version} from one lockfile's text, names lowercased.

    Raises ValueError (including TOML and JSON decode errors) when the file is malformed.
    """
    return _PARSERS.get(name, _requirements)(text)


def named_libraries(locked: dict[str, str], output: str) -> dict[str, str]:
    """Return the locked libraries the output names; only these leave the machine."""
    text = output.lower()
    return {
        name: version
        for name, version in locked.items()
        if any(
            re.search(rf"(?<![\w.@-]){re.escape(spelling)}(?![\w-])", text)
            for spelling in {name, name.replace("-", "_")}
        )
    }


def _toml(text: str) -> dict[str, str]:
    """uv.lock, poetry.lock and Cargo.lock: `[[package]]` tables with a name and version."""
    packages = tomllib.loads(text).get("package", [])
    return {
        str(p["name"]).lower(): str(p["version"])
        for p in packages
        if isinstance(p, dict) and "name" in p and "version" in p
    }


def _requirements(text: str) -> dict[str, str]:
    """Pinned lines (`name==1.2.3`) of a requirements file; ranges are not installed versions."""
    return {
        match[1].lower(): match[2]
        for line in text.splitlines()
        if (match := _REQUIREMENT.match(line))
    }


def _pnpm(text: str) -> dict[str, str]:
    return {match[1].lower(): match[2] for match in _PNPM.finditer(text)}


def _npm_text(text: str) -> dict[str, str]:
    return _npm(json.loads(text))


def _npm(data: object) -> dict[str, str]:
    """package-lock v2/v3 `packages` (keyed by node_modules path), else v1 `dependencies`."""
    packages = (data.get("packages") or data.get("dependencies")) if isinstance(data, dict) else {}
    if not isinstance(packages, dict):
        return {}
    found: dict[str, str] = {}
    # A nested copy (`node_modules/a/node_modules/b`) is not what the project imports.
    for key, value in sorted(packages.items(), key=lambda item: item[0].count("node_modules/")):
        name = key.rpartition("node_modules/")[2]
        if name and isinstance(value, dict) and isinstance(value.get("version"), str):
            found.setdefault(name.lower(), value["version"])
    return found


def _go(text: str) -> dict[str, str]:
    """go.sum lists every version in the build graph; the build selects the highest."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        module, _, rest = line.lower().partition(" ")
        version = rest.split(" ")[0].removesuffix("/go.mod")
        if not version:
            continue
        if module not in found or _numbers(version) > _numbers(found[module]):
            found[module] = version
    return found


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version.split("-", maxsplit=1)[0]))


_PARSERS: dict[str, Callable[[str], dict[str, str]]] = {
    "uv.lock": _toml,
    "poetry.lock": _toml,
    "Cargo.lock": _toml,
    "package-lock.json": _npm_text,
    "pnpm-lock.yaml": _pnpm,
    "go.sum": _go,
}
