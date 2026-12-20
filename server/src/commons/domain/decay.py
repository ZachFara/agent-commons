"""Decay and absorption flags (DESIGN.md §7 "v1", MIT-965): types only."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from uuid import UUID

DecayKind = Literal["stale", "absorbed", "dormant"]


@dataclass(frozen=True)
class DecayFlag:
    """An approved entry whose trends say it may be decaying. Flags never retire anything."""

    entry_id: UUID
    symptom: str
    kind: DecayKind
    reason: str
    trend: float  # weekly change in retrievals per 100 searches, over the trend window
    fixed_in: dict[str, str] | None = None  # proposed for stale entries, when a version is known
    model: str | None = None  # the using model version where the change appeared; not dormant


@dataclass(frozen=True)
class ModelUse:
    """One using model's searches and its retrievals of one entry in the trend window."""

    model: str
    first_seen: datetime
    searches: int
    retrievals: int


@dataclass(frozen=True)
class UsedOutcome:
    """A used outcome with a known result: who used the entry, when, and on which versions."""

    model: str
    model_seen: datetime  # when the using model was first seen, which orders model versions
    at: datetime
    success: bool
    libraries: Mapping[str, str] = field(default_factory=dict)  # asker's entry-library versions
