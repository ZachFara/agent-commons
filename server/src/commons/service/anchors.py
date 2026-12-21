"""What code derives from an entry's text: anchors, error signature (MIT-949), versions.

Both are stored on write (propose, seeds, admin edits). `backfill` computes them for entries
written before they existed, or under older rules, the way `rescan` reruns the risk scanner:
a dry run by default, written only with `apply`.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from commons.domain.anchors import Anchor, entry_anchors
from commons.privacy.environment import fix_library
from commons.privacy.error_signatures import error_signature
from commons.service import events
from commons.service.identity import current_key
from commons.store.connection import Connection
from commons.store.entries import derivable_entries, set_derived


@dataclass(frozen=True)
class Derived:
    """An entry's anchors, its symptom's error signature hash and the versions it applies to."""

    anchors: list[Anchor]
    signature: str | None
    applies_to: str | None  # `name==version` of the fix's library, as verified (note §17)


def derive(symptom: str, fix: str, environment: Mapping[str, object]) -> Derived:
    """Derive the stored fields from an entry's (already redacted) text."""
    found = error_signature(symptom)
    signature = None if found is None else found.hash
    return Derived(entry_anchors(fix, environment), signature, applies_to(fix, environment))


def applies_to(fix: str, environment: Mapping[str, object]) -> str | None:
    """Return the fix's library at the version the entry was verified on, if it has one."""
    libraries = environment.get("libraries")
    if not isinstance(libraries, dict):
        return None
    library = fix_library(fix, [name for name in libraries if isinstance(name, str)])
    version = libraries.get(library)
    return f"{library}=={version}" if library and isinstance(version, str) and version else None


def store_derived(
    conn: Connection, entry_id: UUID, symptom: str, fix: str, environment: Mapping[str, object]
) -> None:
    """Derive and store the entry's anchors and signature (an observed signature stays)."""
    derived = derive(symptom, fix, environment)
    set_derived(conn, entry_id, derived.anchors, derived.signature, derived.applies_to)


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
                after = found.after
                set_derived(conn, found.entry_id, after.anchors, after.signature, after.applies_to)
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
    before = Derived(row["anchors"], row["error_signature_hash"], row["applies_to_versions"])
    after = derive(row["symptom"], row["fix"], row["environment"])
    if row["observed"]:  # the recovery's, which `set_derived` keeps (MIT-1043)
        after = replace(after, signature=before.signature)
    return None if after == before else Backfilled(row["id"], before, after)
