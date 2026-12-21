"""Entry lifecycle (decision 0026): edits, supersession, retirement."""

import re
from dataclasses import dataclass
from uuid import UUID

from commons.domain.decay import UsedOutcome
from commons.domain.errors import InvalidInputError

_NUMBERS = re.compile(r"\d+")

# Automatic retirement (note section 9, MIT-1029): what the credited harmful rate needs.
RETIRE_WINDOW_DAYS = 90  # credited verdicts this recent count, as for reopening (0026)
RETIRE_UNHELPFUL_DAYS = 180  # no credited helpful verdict this long retires an entry
RETIRE_MIN_VERDICTS = 5  # helpful or harmful credited verdicts before the rate means anything
RETIRE_REPORTERS = 2  # distinct reporters behind the harm in a hosted store, so one can't retire
DEFAULT_RETIRE_HARMFUL_RATE = 0.5


@dataclass(frozen=True)
class CreditedVerdict:
    """A credited helpful or harmful verdict on a retrieval; in a hosted store, not the author's."""

    entry_id: UUID
    author: UUID
    reporter: UUID
    recent: bool  # within RETIRE_WINDOW_DAYS
    use: UsedOutcome  # success means helpful; model and asker's versions for the version rule


@dataclass(frozen=True)
class FixedIn:
    """The library release that fixed the problem an entry describes."""

    library: str
    version: str

    @classmethod
    def parse(cls, text: str) -> "FixedIn":
        """Parse 'library==version' (or 'library version')."""
        library, _, version = text.replace("==", " ").strip().partition(" ")
        if not library or not _NUMBERS.search(version):
            msg = "fixed_in must look like library==1.2.3."
            raise InvalidInputError(msg)
        return cls(library.strip().lower(), version.strip())

    def as_json(self) -> dict[str, str]:
        """Return the stored form."""
        return {"library": self.library, "version": self.version}


def is_older(version: object, than: str) -> bool:
    """Whether `version` sorts before `than`, comparing their numbers left to right."""
    if not isinstance(version, str) or not _NUMBERS.search(version):
        return False
    mine = [int(n) for n in _NUMBERS.findall(version)]
    fixed = [int(n) for n in _NUMBERS.findall(than)]
    width = max(len(mine), len(fixed))
    return mine + [0] * (width - len(mine)) < fixed + [0] * (width - len(fixed))


def shown_despite_fix(fixed_in: object, asked_libraries: object) -> bool:
    """Whether a retired entry still helps this caller: they run a version before the fix."""
    if not isinstance(fixed_in, dict) or not isinstance(asked_libraries, dict):
        return False
    versions = {str(name).lower(): v for name, v in asked_libraries.items()}
    asked = versions.get(str(fixed_in.get("library", "")).lower())
    return is_older(asked, str(fixed_in.get("version", "")))


def require_reason(reason: str | None) -> str:
    """Lifecycle changes always say why."""
    if not (reason or "").strip():
        msg = "Say why (reason)."
        raise InvalidInputError(msg)
    return (reason or "").strip()


def retire_harmful_rate(raw: str | None) -> float:
    """Parse COMMONS_RETIRE_HARMFUL_RATE, the credited harmful rate that retires an entry.

    At least 0 and below 1; the default 0.5 retires an entry when most of its verdicts say harm.
    """
    try:
        rate = DEFAULT_RETIRE_HARMFUL_RATE if raw is None else float(raw)
    except ValueError:
        rate = -1.0
    if not 0 <= rate < 1:
        msg = "COMMONS_RETIRE_HARMFUL_RATE must be a number from 0 up to, not including, 1."
        raise InvalidInputError(msg)
    return rate


def harmful_enough(
    harmful: int, decided: int, reporters: int, threshold: float, *, hosted: bool
) -> bool:
    """Whether credited verdicts retire an entry: enough of them, from enough reporters.

    A local store is one reporter acting for the whole machine (note section 9's first phase,
    a personal memory), so there one reporter's harm is enough.
    """
    return (
        decided >= RETIRE_MIN_VERDICTS
        and reporters >= (RETIRE_REPORTERS if hosted else 1)
        and harmful > threshold * decided
    )
