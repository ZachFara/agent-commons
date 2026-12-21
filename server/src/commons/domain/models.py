"""Model names (decision 0009): reporter-supplied text, so kept to an id's shape (MIT-987)."""

import re
from dataclasses import asdict, dataclass

UNKNOWN_MODEL = "unknown"

# An id, not prose: no spaces, so a name can't carry instructions to an agent that reads it.
# `/` and `[]` beyond the ticket's set, for gateway ids (provider/model) and `[1m]` suffixes.
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")


def model_name(raw: str | None) -> str:
    """Return the trimmed name if it looks like a model id, else `unknown`.

    Hooks and agents send it on every call, so a bad one is recorded as unknown rather than
    failing the call.
    """
    name = (raw or "").strip()
    return name if _MODEL.fullmatch(name) else UNKNOWN_MODEL


# Commons hooks are Claude Code hooks: other clients get only the MCP tools (DESIGN.md §5).
HOOK_HARNESS = "claude-code"


@dataclass(frozen=True)
class Agent:
    """Which agent wrote, reviewed or was shown an entry (note §17), beside its model.

    `harness` and `harness_version` are what an MCP client names itself on connecting; None
    is unknown, as is `subagent` when the call doesn't say.
    """

    harness: str | None = None
    harness_version: str | None = None
    subagent: bool | None = None

    @classmethod
    def named(cls, harness: str | None, harness_version: str | None) -> "Agent":
        """Keep client-supplied names only when they look like ids, as model names are."""
        return cls(_id_or_none(harness), _id_or_none(harness_version))

    def as_json(self) -> dict[str, object] | None:
        """Return the stored form, known fields only; None when nothing is known."""
        known = {k: v for k, v in asdict(self).items() if v is not None}
        return known or None


def _id_or_none(text: str | None) -> str | None:
    return text if text and _MODEL.fullmatch(text) else None
