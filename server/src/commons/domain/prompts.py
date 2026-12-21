"""The agent-facing text a server served, as one hashed version (decision MIT-566)."""

import hashlib
import json
import tomllib
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal, TypeVar

# Mirrors the Postgres enum `prompt_kind`: text the MCP server serves, text the installed hook
# client shows (MIT-609), and the surfaces in docs/text-surfaces.md that later tickets version:
# capture prompts, injection templates, the fallback summarizer, an LLM judge (MIT-967), the
# agent reviewer (MIT-1028).
PromptKind = Literal["server", "hooks", "capture", "injection", "fallback", "judge", "review"]


@dataclass(frozen=True)
class PromptVersion:
    """Every surface the agent reads, {surface: text}, and the SHA-256 that names them.

    Surfaces hold templates, never formatted text, so ids and counts never change the hash.
    A hook version a hosted server doesn't recognize has no surfaces and only the 12
    characters the client sent as its hash.
    """

    label: str  # the variant name and the extras switched on, e.g. `baseline:w-a0...+record`
    surfaces: dict[str, str] | None
    hash: str  # 64 hex characters; shown as the first 12
    kind: PromptKind = "server"


def prompt_version(
    label: str, surfaces: dict[str, str], kind: PromptKind = "server"
) -> PromptVersion:
    """Hash canonical JSON of `surfaces`, so their order never matters and every character does."""
    canonical = json.dumps(surfaces, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    return PromptVersion(label=label, surfaces=dict(surfaces), hash=digest, kind=kind)


# Every prompt, template, description and rubric lives in this one folder (the note's section
# 15, MIT-1028). Reading packaged text is like importing a constant: it never changes at run time.
T = TypeVar("T", list[object], dict[str, object])
PROMPTS = Path(__file__).parents[1] / "prompts"


@dataclass(frozen=True)
class PromptFile:
    """One `prompts/<name>.toml` file. Keys take dots for nested tables: `argument.propose`."""

    name: str
    values: dict[str, object]

    def _get(self, key: str) -> object:
        value: object = self.values
        for part in key.split("."):
            if not isinstance(value, dict) or part not in value:
                msg = f"prompts/{self.name}.toml has no {key}"
                raise KeyError(msg)
            value = value[part]
        return value

    def text(self, key: str) -> str:
        """Return one prompt's text."""
        return _str(self._get(key), key)

    def texts(self, key: str) -> tuple[str, ...]:
        """Return a list of texts, such as the wording options of one surface."""
        return tuple(_str(item, key) for item in _of(list, self._get(key), key))

    def table(self, key: str) -> dict[str, str]:
        """Return a table's texts by key, in file order; nested tables are left out."""
        found = _of(dict, self._get(key), key)
        return {name: value for name, value in found.items() if isinstance(value, str)}

    def tables(self, key: str) -> tuple[dict[str, str], ...]:
        """Return an array of tables, such as one table per wording option."""
        return tuple(
            {name: _str(value, key) for name, value in _of(dict, item, key).items()}
            for item in _of(list, self._get(key), key)
        )


def _of(kind: type[T], value: object, key: str) -> T:
    if not isinstance(value, kind):
        msg = f"prompt {key} is not a {kind.__name__}"
        raise TypeError(msg)
    return value


def _str(value: object, key: str) -> str:
    if not isinstance(value, str):
        msg = f"prompt {key} is not text"
        raise TypeError(msg)
    return value


@cache
def prompt_file(name: str) -> PromptFile:
    """Read `prompts/<name>.toml`."""
    text = (PROMPTS / f"{name}.toml").read_text(encoding="utf-8")
    return PromptFile(name, tomllib.loads(text))
