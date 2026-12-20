"""What code derives from an entry's text: its anchors and error signature (MIT-949).

Both are stored on write (propose, seeds, admin edits). `backfill` computes them for entries
written before they existed, or under older rules, the way `rescan` reruns the risk scanner:
a dry run by default, written only with `apply`.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from commons.domain.anchors import Anchor, entry_anchors
from commons.privacy.error_signatures import error_signature
from commons.service import events
from commons.service.identity import current_key
from commons.store.connection import Connection
from commons.store.entries import derivable_entries, set_derived


@dataclass(frozen=True)
class Derived:
    """An entry's anchors and the hash of its symptom's error signature, if it shows one."""

    anchors: list[Anchor]
    signature: str | None


def derive(symptom: str, fix: str, environment: Mapping[str, object]) -> Derived:
    """Derive the stored fields from an entry's (already redacted) text."""
    found = error_signature(symptom)
    return Derived(entry_anchors(fix, environment), None if found is None else found.hash)


def store_derived(
    conn: Connection, entry_id: UUID, symptom: str, fix: str, environment: Mapping[str, object]
) -> None:
    """Derive and store the entry's anchors and signature."""
    derived = derive(symptom, fix, environment)
    set_derived(conn, entry_id, derived.anchors, derived.signature)


@dataclass(frozen=True)
class Backfilled:
    """One entry whose stored anchors or signature differ from what the code derives now."""

    entry_id: UUID
    before: Derived
    after: Derived


def backfill(conn: Connection, *, apply: bool) -> list[Backfilled]:
    """Return every entry whose derived fields would change; with `apply`, store them."""
    changed = []
    with conn.transaction():
        for row in derivable_entries(conn):
            found = _backfilled(row)
            if found is None:
                continue
            changed.append(found)
            if apply:
                set_derived(conn, found.entry_id, found.after.anchors, found.after.signature)
    if apply:
        actor = current_key()
        events.event(
            "admin_action",
            severity="NOTICE",
            action="backfill-anchors",
            ok=True,
            result=f"{len(changed)} backfilled",
            key_id=None if actor is None else str(actor),
        )
    return changed


def _backfilled(row: dict[str, Any]) -> Backfilled | None:
    before = Derived(row["anchors"], row["error_signature_hash"])
    after = derive(row["symptom"], row["fix"], row["environment"])
    return None if after == before else Backfilled(row["id"], before, after)
