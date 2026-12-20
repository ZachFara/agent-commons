"""Model names (decision 0009): reporter-supplied text, so kept to an id's shape (MIT-987)."""

import re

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
