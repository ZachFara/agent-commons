"""Pushing entries into an agent's context: the paths, their config, and a cue (MIT-950)."""

from dataclasses import dataclass, field
from typing import Literal, cast, get_args

from commons.domain.errors import InvalidInputError

# Hooks that put entries in front of the agent without being asked (DESIGN.md §5). The
# retrievals `path` check also allows `search`, `mcp_get` and `subagent`, the pull paths.
PushPath = Literal[
    "failure", "test_output", "install", "edit", "prompt", "session_index", "stop", "compaction"
]
PUSH_PATHS: tuple[PushPath, ...] = get_args(PushPath)
# Where an agent asked: the `search` tool, `commons_get`, or either from the commons-researcher
# subagent, which marks its calls (MIT-954).
PullPath = Literal["search", "mcp_get", "subagent"]
RiskyMode = Literal["warn", "skip"]

DEFAULT_MIN_SCORE = 0.3  # relevance x version factor x outcome score; 0.5 is a new entry's prior
PROMPT_MIN_SCORE = 0.5  # a prompt is a weak cue, so only confident matches
# The holdout (MIT-958) withholds this share of pushes, 10% to 20%. It is never switched off
# (MIT-1024): 0 means off only where the caller allows it (eval and tests), else the default.
HOLDOUT_RATE = 0.15
HOLDOUT_RANGE = (0.10, 0.20)
# Before an install or edit nothing has gone wrong yet, so these push less than on a failure.
ACTION_MIN_SCORE = 0.4
DEFAULT_ON = frozenset({"failure", "test_output", "install", "session_index", "stop"})


@dataclass(frozen=True)
class PathConfig:
    """One push path's switch and the score a hit needs to be injected on it."""

    enabled: bool
    min_score: float


def _default_paths() -> dict[str, PathConfig]:
    # The note's suggested defaults (§14): failure, install and Stop on, a small start index.
    # test_output is the same cue as a failed command. Edit and compaction are off; the prompt
    # path is off too: it fires on every prompt and its cue is the weakest.
    paths: dict[str, PathConfig] = {
        path: PathConfig(enabled=path in DEFAULT_ON, min_score=DEFAULT_MIN_SCORE)
        for path in PUSH_PATHS
    }
    paths["prompt"] = PathConfig(enabled=False, min_score=PROMPT_MIN_SCORE)
    paths["install"] = PathConfig(enabled=True, min_score=ACTION_MIN_SCORE)
    paths["edit"] = PathConfig(enabled=False, min_score=ACTION_MIN_SCORE)
    return paths


@dataclass(frozen=True)
class InjectionConfig:
    """The `injection` section of the commons config (INSTALL.md); defaults per the design."""

    paths: dict[str, PathConfig] = field(default_factory=_default_paths)
    session_token_budget: int = 1500
    max_entries_per_injection: int = 2
    once_per_entry_per_session: bool = True
    risky: RiskyMode = "skip"
    holdout_rate: float = HOLDOUT_RATE
    session_index_size: int = 3  # titles in the SessionStart index; 0 turns it off


_SETTINGS = frozenset(
    {
        "session_token_budget",
        "max_entries_per_injection",
        "once_per_entry_per_session",
        "risky",
        "holdout_rate",
        "session_index_size",
    }
)


def injection_config(
    raw: object, *, holdout_off: bool = False, default: InjectionConfig | None = None
) -> InjectionConfig:
    """Parse a config's `injection` object over `default`; InvalidInputError if malformed.

    Shape: `{"failure": {"enabled": false, "min_score": 0.4}, "session_token_budget": 800}`.
    Unknown keys are refused, so a misspelt path never silently keeps its default.
    `holdout_off` lets `holdout_rate` be 0: eval and test sessions only. Elsewhere a 0 runs at
    the default rate, so an old config keeps its pushes and the holdout stays on.
    `default` is the design's defaults unless given (a hosted store's own config, MIT-1039).
    """
    default = default or InjectionConfig()
    if raw is None:
        return default
    if not isinstance(raw, dict):
        msg = "injection must be an object."
        raise InvalidInputError(msg)
    if unknown := set(raw) - set(default.paths) - _SETTINGS:
        msg = f"injection has unknown settings: {', '.join(sorted(map(str, unknown)))}."
        raise InvalidInputError(msg)
    risky = raw.get("risky", default.risky)
    if risky not in get_args(RiskyMode):
        msg = "injection.risky must be warn or skip."
        raise InvalidInputError(msg)
    return InjectionConfig(
        paths={
            path: _path_config(path, raw[path], setting) if path in raw else setting
            for path, setting in default.paths.items()
        },
        session_token_budget=_count(raw, "session_token_budget", default.session_token_budget, 0),
        max_entries_per_injection=_count(
            raw, "max_entries_per_injection", default.max_entries_per_injection, 1
        ),
        once_per_entry_per_session=_flag(
            "once_per_entry_per_session",
            raw.get("once_per_entry_per_session", default.once_per_entry_per_session),
        ),
        risky=cast("RiskyMode", risky),
        holdout_rate=_holdout_rate(
            raw.get("holdout_rate", default.holdout_rate), holdout_off=holdout_off
        ),
        session_index_size=_count(raw, "session_index_size", default.session_index_size, 0),
    )


def stricter(client: InjectionConfig, server: InjectionConfig) -> InjectionConfig:
    """Each setting at whichever of the two bounds injection more (MIT-982).

    A hosted client may tighten the server's settings but never loosen them.
    """
    return InjectionConfig(
        paths={
            path: PathConfig(
                enabled=limit.enabled and client.paths[path].enabled,
                min_score=max(limit.min_score, client.paths[path].min_score),
            )
            for path, limit in server.paths.items()
        },
        session_token_budget=min(client.session_token_budget, server.session_token_budget),
        max_entries_per_injection=min(
            client.max_entries_per_injection, server.max_entries_per_injection
        ),
        once_per_entry_per_session=(
            client.once_per_entry_per_session or server.once_per_entry_per_session
        ),
        risky="skip" if "skip" in {client.risky, server.risky} else "warn",
        session_index_size=min(client.session_index_size, server.session_index_size),
        holdout_rate=max(client.holdout_rate, server.holdout_rate),  # more withheld, less pushed
    )


def _holdout_rate(value: object, *, holdout_off: bool) -> float:
    low, high = HOLDOUT_RANGE
    if isinstance(value, bool) or not isinstance(value, int | float):
        value = -1
    if value == 0 and not holdout_off:  # a legacy "off" (INSTALL.md once offered it) runs on
        return HOLDOUT_RATE
    if not (low <= value <= high or (holdout_off and value == 0)):
        msg = f"injection.holdout_rate must be from {low} to {high}: the holdout is never off."
        raise InvalidInputError(msg)
    return float(value)


def _path_config(path: str, value: object, default: PathConfig) -> PathConfig:
    if not isinstance(value, dict) or not set(value) <= {"enabled", "min_score"}:
        msg = f"injection.{path} must be an object with enabled and min_score."
        raise InvalidInputError(msg)
    score = value.get("min_score", default.min_score)
    if isinstance(score, bool) or not isinstance(score, int | float) or not 0 <= score <= 1:
        msg = f"injection.{path}.min_score must be a number from 0 to 1."
        raise InvalidInputError(msg)
    enabled = _flag(f"{path}.enabled", value.get("enabled", default.enabled))
    return PathConfig(enabled=enabled, min_score=float(score))


def _count(raw: dict[str, object], key: str, default: int, minimum: int) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        msg = f"injection.{key} must be a whole number of at least {minimum}."
        raise InvalidInputError(msg)
    return value


def _flag(key: str, value: object) -> bool:
    if not isinstance(value, bool):
        msg = f"injection.{key} must be true or false."
        raise InvalidInputError(msg)
    return value


@dataclass(frozen=True)
class Cue:
    """What a push path saw that might call for an entry: its text and the environment.

    `query` is matched the way `search` matches (error text, a package name, a prompt).
    `signature` is a failure's error signature hash: entries with that signature go first,
    and a session is pushed entries for it once, however often it fails (MIT-951).
    `check` is the command key of the failing check that cued it, if one did. `error_type` is
    the failure's, the only part of `query` a hosted server gets outside full_trace (MIT-994).
    """

    path: PushPath
    query: str
    environment: dict[str, object] | None = None
    signature: str | None = None
    check: str | None = None
    error_type: str | None = None


def push_path(value: object) -> PushPath:
    """Return `value` as a push path, or raise InvalidInputError."""
    for path in PUSH_PATHS:
        if value == path:
            return path
    msg = f"path must be one of {', '.join(PUSH_PATHS)}."
    raise InvalidInputError(msg)


def clip(text: str, limit: int) -> str:
    """Return `text` on one line, cut to at most `limit` characters with an ellipsis."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: max(limit - 1, 0)].rstrip() + "…"
