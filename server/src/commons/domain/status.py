from dataclasses import dataclass
from typing import get_args
from uuid import UUID

from commons.domain.decay import DecayFlag, DecayKind
from commons.domain.entries import EntryStatus
from commons.domain.recoveries import RecoveryCounts


@dataclass(frozen=True)
class TopEntry:
    """An entry ranked by how often it worked when used."""

    entry_id: UUID
    symptom: str
    used_outcomes: int
    successes: int

    def success_rate(self) -> float:
        """Fraction of used outcomes that succeeded."""
        return self.successes / self.used_outcomes


@dataclass(frozen=True)
class StoreStatus:
    """Store statistics (DESIGN.md §4 status)."""

    entries_by_status: dict[EntryStatus, int]
    awaiting_human_review: int
    retrievals_30d: int
    tasks_30d: int
    outcomes_30d: int
    top_entries: list[TopEntry]
    recoveries_30d: RecoveryCounts
    decaying: tuple[DecayFlag, ...] = ()
    pushes_without_holdout_30d: int = 0  # pushes drawn with the holdout turned off (MIT-958)

    def decay_counts(self) -> dict[DecayKind, int]:
        """How many entries carry each decay flag."""
        return {k: sum(f.kind == k for f in self.decaying) for k in get_args(DecayKind)}
