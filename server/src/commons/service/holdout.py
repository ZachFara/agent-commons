"""The holdout's effect estimates, per entry and per push path (MIT-958)."""

import os
from uuid import UUID

from commons.domain.errors import InvalidInputError
from commons.domain.holdout import Arm, Comparison, compare
from commons.store.connection import Connection
from commons.store.holdout import entry_arms, holdout_arms

MIN_N_SETTING = "COMMONS_HOLDOUT_MIN_N"
DEFAULT_MIN_N = 20
_EMPTY = {True: Arm(0, 0), False: Arm(0, 0)}


def min_n() -> int:
    """Pushes with a known check each arm needs before an effect is shown (env setting)."""
    raw = os.environ.get(MIN_N_SETTING, str(DEFAULT_MIN_N))
    if not raw.strip().isdigit() or int(raw) < 1:
        msg = f"{MIN_N_SETTING} must be a whole number of at least 1."
        raise InvalidInputError(msg)
    return int(raw)


def entry_comparison(conn: Connection, entry_id: UUID) -> Comparison:
    """Compare the entry's pushes shown and withheld, over every path."""
    arms = _arms(holdout_arms(conn, entry_id), by_path=False).get("", _EMPTY)
    return compare(arms[True], arms[False], min_n())


def path_comparisons(conn: Connection) -> dict[str, Comparison]:
    """Compare pushes shown and withheld on each path that has any, over every entry."""
    least = min_n()
    arms = _arms(holdout_arms(conn, None), by_path=True)
    return {path: compare(both[True], both[False], least) for path, both in sorted(arms.items())}


def entry_comparisons(conn: Connection) -> dict[str, Comparison]:
    """Compare pushes shown and withheld for every entry that has any, keyed by entry id."""
    least = min_n()
    arms = _arms(entry_arms(conn), by_path=True)
    return {entry: compare(both[True], both[False], least) for entry, both in arms.items()}


def _arms(rows: list[tuple[str, bool, int, int]], *, by_path: bool) -> dict[str, dict[bool, Arm]]:
    """Sum the rows into a shown and a withheld arm per path (or one pair for all paths)."""
    sums: dict[str, dict[bool, Arm]] = {}
    for path, shown, n, passed in rows:
        both = sums.setdefault(path if by_path else "", dict(_EMPTY))
        both[shown] = Arm(both[shown].n + n, both[shown].successes + passed)
    return sums
