"""Are two attempts the same check? A learned matcher for pairs exact keys miss (MIT-946).

Agents rewrite a command between attempts (`pytest tests/x.py` then `pytest tests/x.py -x
--lf`), so the recovery detector's exact matches (test id, command key, error signature) miss
some retries. For a run whose command key no failing check has, the detector asks this
logistic regression whether it repeats a failing command, and takes the match only at or
above `THRESHOLD`, chosen for at least 0.9 precision on a held-out split.

The features are cheap enough for every hook: whether both ran tests, program and subcommand,
token overlap of the command keys, whether one's arguments (words that aren't options) are
all among the other's, a shared target (a file, a test node or a test id), the same error
signature, token overlap of the agent's descriptions of the two commands, whether a file
changed between them, and the gap. Descriptions leave the machine only as their words' keyed hashes
(`description_words`), so overlap can be measured without the words.

The coefficients are fitted by `python -m tools.matcher_pairs fit` on the agent-labelled pairs
in `tools/matcher/pairs.jsonl` under `tools/matcher/rubric.md` (decision record
`2026-12-20-MIT-946-learned-matcher.md`). Bump `MATCHER_VERSION` with every refit.
"""

import hashlib
import hmac
import math
import re
from dataclasses import dataclass
from datetime import datetime

from commons.domain.retries import program_of

MATCHER_VERSION = 1
FEATURES = (
    "both_tests",
    "same_program",
    "same_subcommand",
    "key_overlap",
    "arguments_contained",
    "same_target",
    "same_signature",
    "description_overlap",
    "code_changed",
    "gap",
)
# Fitted by `python -m tools.matcher_pairs fit`: the intercept, then one weight per feature.
COEFFICIENTS = (
    -4.1424,
    1.0064,
    1.0142,
    -0.5805,
    1.274,
    1.1866,
    0.9339,
    -0.0661,
    1.4077,
    -0.2249,
    -0.8584,
)
# The lowest threshold with at least 0.9 held-out precision (decision record); None turns it off.
THRESHOLD: float | None = 0.2974
GAP_MINUTES = 60  # the gap feature saturates here, the capture window's default

MAX_DESCRIPTION_WORDS = 32
_WORD = re.compile(r"[a-z0-9]{2,}")
_TARGET = re.compile(r"[/:]|\.[a-z]+$")  # a path, a test node (`x.py::t`) or a file


@dataclass(frozen=True)
class Attempt:
    """One command run as the matcher sees it: no command text beyond its normalized key."""

    key: str  # domain/commands.py's command key
    at: datetime
    description_words: frozenset[str] = frozenset()  # `description_words` of its description
    signature: str | None = None  # its error signature's hash, if it failed with one
    tests: frozenset[str] = frozenset()  # the test ids it ran
    is_test: bool = False  # it ran tests (domain/observations.py)


def description_words(description: str, key: bytes) -> list[str]:
    """Return the description's distinct words, each as 12 hex chars of an HMAC under `key`.

    The key never leaves the machine, so the server can compare two descriptions' words
    without being able to look them up.
    """
    words = sorted(set(_WORD.findall(description.lower())))[:MAX_DESCRIPTION_WORDS]
    return [hmac.new(key, word.encode(), hashlib.sha256).hexdigest()[:12] for word in words]


def same_intent(earlier: Attempt, later: Attempt) -> bool:
    """Whether the agent described both commands in the same words (design note §8, step 4).

    The detector takes this before the classifier, as its own step: `matched_by = description`.
    """
    return bool(earlier.description_words) and earlier.description_words == later.description_words


def features(earlier: Attempt, later: Attempt, *, code_changed: bool) -> tuple[float, ...]:
    """Return the pair's features, in `FEATURES` order."""
    first, second = earlier.key.split(), later.key.split()
    program, other = program_of(first), program_of(second)
    same_program = program is not None and other is not None and program.name == other.name
    gap = (later.at - earlier.at).total_seconds() / 60
    return (
        float(earlier.is_test and later.is_test),
        float(same_program),
        float(same_program and program is not None and program == other),
        _overlap(set(first), set(second)),
        float(_contained(_arguments(first), _arguments(second))),
        float(bool(_targets(first) & _targets(second) or earlier.tests & later.tests)),
        float(earlier.signature is not None and earlier.signature == later.signature),
        _overlap(earlier.description_words, later.description_words),
        float(code_changed),
        min(max(gap, 0.0), GAP_MINUTES) / GAP_MINUTES,
    )


def probability(values: tuple[float, ...], coefficients: tuple[float, ...] = COEFFICIENTS) -> float:
    """Return the model's probability that the pair is the same check."""
    score = coefficients[0] + sum(w * x for w, x in zip(coefficients[1:], values, strict=True))
    return 1 / (1 + math.exp(-max(min(score, 30.0), -30.0)))


def same_check(earlier: Attempt, later: Attempt, *, code_changed: bool) -> float | None:
    """Return the pair's probability if it clears `THRESHOLD`, else None (always, when off)."""
    if THRESHOLD is None:
        return None
    found = probability(features(earlier, later, code_changed=code_changed))
    return found if found >= THRESHOLD else None


def _overlap(first: set[str] | frozenset[str], second: set[str] | frozenset[str]) -> float:
    union = first | second
    return len(first & second) / len(union) if union else 0.0


def _arguments(words: list[str]) -> set[str]:
    return {word for word in words[1:] if not word.startswith("-")}


def _contained(first: set[str], second: set[str]) -> bool:
    """Whether one command's arguments are all among the other's: a rerun, wider or narrower."""
    return first <= second or second <= first


def _targets(words: list[str]) -> set[str]:
    return {w for w in words[1:] if not w.startswith(("-", "<")) and _TARGET.search(w)}
