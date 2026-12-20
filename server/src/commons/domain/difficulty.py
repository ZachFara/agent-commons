"""Difficulty per error signature (MIT-964; the design note's section 10).

The episodes it is computed from, and what `commons rank` stores per signature.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Episode:
    """One check failing on an error signature: solved (a recovery) or abandoned (censored)."""

    signature: str
    model: str  # the task's model; "" when the hooks never saw one
    attempts: int  # distinct failed attempts: the code changed before each one after the first
    solved: bool
    seconds: float  # first failure to pass; to the last failure if abandoned
    command_length: int | None = None  # of the passing command's key; solved only


@dataclass(frozen=True)
class SignatureDifficulty:
    """How hard one error signature was, over every episode seen for it."""

    signature: str
    episodes: int
    solved: int
    mean_attempts: float  # Kaplan-Meier restricted mean of model-adjusted attempts
    difficulty: float  # mean_attempts shrunk toward the global mean
    median_seconds_to_fix: float | None  # over solved episodes
