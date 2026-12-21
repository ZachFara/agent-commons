"""Files kept on this machine only: hook logs and per-task spools (decision 0016)."""

import hashlib
import json
import os
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path

from commons.domain.reporters import PRIVACY_DEFAULTS, PrivacyDefault
from commons.domain.usage import ArtifactFrequencies
from commons.privacy.environment import public_names


def state_dir() -> Path:
    """Return $COMMONS_STATE_DIR, else $XDG_STATE_HOME/agent-commons (~/.local/state)."""
    if explicit := os.environ.get("COMMONS_STATE_DIR"):
        return Path(explicit)
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "agent-commons"


def spool_path(session_id: str) -> Path:
    """Return the session's local spool: edit text and commands, never sent anywhere.

    Keyed by a hash of the session id, which works without a task id (hosted mode) and
    can't be used to escape the directory.
    """
    name = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return state_dir() / "sessions" / f"{name}.jsonl"


def append_spool(session_id: str, record: dict[str, object]) -> None:
    """Append one record, stamped with when it happened, to the task's spool (this user only)."""
    record = {**record, "at": datetime.now(UTC).isoformat()}
    path = spool_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as spool:
        spool.write(json.dumps(record) + "\n")


def read_spool(session_id: str) -> list[dict[str, object]]:
    """Return the session's spooled records, oldest first; empty if there are none."""
    path = spool_path(session_id)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


INSTALL_KEY_BYTES = 32


def install_key() -> bytes | None:
    """Return this install's secret for keyed hashes (MIT-983), made on first use.

    It never leaves the machine, so a hash made with it can be matched only here. None when
    the file holds anything but a whole key: callers then leave hashed fields out rather
    than hash under a short key.
    """
    path = state_dir() / "install-key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        draft = path.with_name(f"install-key.{os.getpid()}")
        descriptor = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "wb") as file:
            file.write(secrets.token_bytes(INSTALL_KEY_BYTES))
        try:
            os.link(draft, path)  # whole or absent; fails if another hook made it first
        except FileExistsError:
            pass
        finally:
            draft.unlink()
    for attempt in range(5):  # a key written by an older client may still be landing
        key = path.read_bytes()
        if len(key) == INSTALL_KEY_BYTES:
            return key
        time.sleep(0.01 * (attempt + 1))
    return None


SPOOL_RETENTION_DAYS = 30


def prune_spools(now: float | None = None) -> int:
    """Delete spools untouched for SPOOL_RETENTION_DAYS; return how many were removed."""
    directory = state_dir() / "sessions"
    if not directory.exists():
        return 0
    cutoff = (now if now is not None else time.time()) - SPOOL_RETENTION_DAYS * 86400
    removed = 0
    for path in [
        *directory.glob("*.jsonl"),
        *directory.glob("*.store.json"),
        *directory.glob("*.libraries.json"),
        *directory.glob("*.salt"),
    ]:
        if path.stat().st_mtime < cutoff:
            path.unlink()
            removed += 1
    return removed


FREQUENCIES_MAX_AGE = 86400  # seconds: hooks fetch artifact counts once a day (decision 0036)


def cached_frequencies(now: float | None = None) -> ArtifactFrequencies | None:
    """Return the artifact counts fetched in the last day, if any."""
    path = state_dir() / "artifact-frequencies.json"
    if not path.exists():
        return None
    age = (now if now is not None else time.time()) - path.stat().st_mtime
    if age > FREQUENCIES_MAX_AGE:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return ArtifactFrequencies(int(data["entries"]), dict(data["counts"]))
    except (ValueError, KeyError, TypeError):
        return None


def save_frequencies(frequencies: ArtifactFrequencies) -> None:
    """Cache artifact counts for a day."""
    path = state_dir() / "artifact-frequencies.json"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    data = {"entries": frequencies.entries, "counts": dict(frequencies.counts)}
    path.write_text(json.dumps(data), encoding="utf-8")


def _public_packages_path(source: str) -> Path:
    name = hashlib.sha256(source.encode("utf-8")).hexdigest()[:32]
    return state_dir() / f"public-packages-{name}.json"


def cached_public_packages(source: str, now: float | None = None) -> frozenset[str] | None:
    """Return the public package names `source` gave in the last day, if any.

    `source` is a store's URL or REGISTRIES: one cache each, so no store's list can stand in
    for another's (MIT-1003).
    """
    path = _public_packages_path(source)
    try:
        if (now if now is not None else time.time()) - path.stat().st_mtime > FREQUENCIES_MAX_AGE:
            return None
        names = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return public_names(names)


def save_public_packages(source: str, names: frozenset[str]) -> None:
    """Cache the public package names `source` gave, for a day (MIT-994)."""
    path = _public_packages_path(source)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(sorted(names)), encoding="utf-8")


REFRESH_RETRY = 600  # seconds between background refreshes of one public list


def claim_refresh(source: str, now: float | None = None) -> bool:
    """Return whether to start a refresh of `source`'s list: at most once per REFRESH_RETRY.

    So a fetch that keeps failing isn't restarted by every cue (MIT-1003).
    """
    path = _public_packages_path(source).with_suffix(".refreshing")
    try:
        if (now if now is not None else time.time()) - path.stat().st_mtime < REFRESH_RETRY:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.touch()
    return True


def _libraries_path(session_id: str) -> Path:
    name = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return state_dir() / "sessions" / f"{name}.libraries.json"


def cached_libraries(session_id: str) -> dict[str, str] | None:
    """Return the repo's locked library versions read earlier in this session, if any."""
    path = _libraries_path(session_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else None


def save_libraries(session_id: str, libraries: dict[str, str]) -> None:
    """Keep the repo's locked library versions for the rest of the session."""
    path = _libraries_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(libraries, file)


def session_salt(session_id: str) -> bytes:
    """Return the session's random key for hashing its descriptions' words (MIT-946).

    It never leaves the machine, so whoever stores the hashes can't look the words up, and
    two sessions' hashes of one word differ.
    """
    name = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    path = state_dir() / "sessions" / f"{name}.salt"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    salt = secrets.token_bytes(32)
    # Written whole under a private name, then linked into place, so a concurrent hook of the
    # session never reads a half-written key; the name ends .salt so pruning finds strays.
    draft = path.with_name(f"{name}-{secrets.token_hex(8)}.salt")
    with os.fdopen(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(salt)
    try:
        os.link(draft, path)
    except FileExistsError:  # made by an earlier hook of the session
        existing = path.read_bytes()
        if len(existing) == len(salt):
            return existing
        draft.replace(path)  # a short key, never to be used: take its place
    finally:
        draft.unlink(missing_ok=True)
    return salt


def count_skipped_injection(path: str) -> None:
    """Add one to the push path's count of injections skipped because the store was slow."""
    counts_path = state_dir() / "injection-timeouts.json"
    try:
        counts = json.loads(counts_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        counts = {}
    if not isinstance(counts, dict):
        counts = {}
    counts[path] = int(counts.get(path, 0)) + 1
    counts_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    counts_path.write_text(json.dumps(counts), encoding="utf-8")


def _store_path(session_id: str) -> Path:
    name = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return state_dir() / "sessions" / f"{name}.store.json"


_DROP_OWED = "drop_to_entry"
_STICKY = ("privacy_mode", _DROP_OWED)


def bind_store(session_id: str, server: tuple[str, str] | None) -> None:
    """Record which store this session uses, at its start (decision 0031).

    Later hooks for the session go there even if the machine's config changes, so a
    session's hooks and its MCP server never point at different stores.
    """
    data = {"store": "local"} if server is None else {"store": server[0], "key": server[1]}
    # A resume binds afresh, but a drop to entry stays, and so does its unsent POST (MIT-1038).
    kept = {key: value for key, value in _binding(session_id).items() if key in _STICKY}
    _write_binding(session_id, {**data, **kept})


def bind_privacy_mode(session_id: str, mode: str | None) -> None:
    """Add the task's privacy mode, from the hosted session-start, to the session's binding.

    None (a server from before the mode was returned) removes any mode stored earlier.
    """
    data = _binding(session_id)
    data.pop("privacy_mode", None)
    if mode is not None:
        data["privacy_mode"] = mode
    _write_binding(session_id, data)


def bind_lower_privacy_mode(session_id: str, mode: str | None) -> None:
    """Bind a session start's privacy mode, never above the one the session is bound to.

    A session that dropped to entry stays entry on resume, whatever the store says (MIT-1038).
    """
    stored = _binding(session_id).get("privacy_mode")
    if stored is not None:
        mode = min(stored, mode, key=_privacy_rank)
    bind_privacy_mode(session_id, mode)


def _privacy_rank(mode: str | None) -> int:
    """Rank a mode by how much it sends; an unknown one ranks as entry, as it is read."""
    known = next((known for known in PRIVACY_DEFAULTS if known == mode), "entry")
    return PRIVACY_DEFAULTS.index(known)


def owe_drop_to_entry(session_id: str, *, owed: bool) -> None:
    """Note whether the store has yet to acknowledge the session's drop to entry (MIT-1038)."""
    data = _binding(session_id)
    data.pop(_DROP_OWED, None)
    if owed:
        data[_DROP_OWED] = "owed"
    _write_binding(session_id, data)


def drop_to_entry_owed(session_id: str) -> bool:
    """Say whether the session's drop to entry still has to reach the store."""
    return _DROP_OWED in _binding(session_id)


def bound_privacy_mode(session_id: str) -> PrivacyDefault:
    """Return the privacy mode stored with the session's binding; `entry` if none was."""
    mode = _binding(session_id).get("privacy_mode")
    return next((known for known in PRIVACY_DEFAULTS if known == mode), "entry")


def bound_store(session_id: str) -> dict[str, str] | None:
    """Return the store the session was bound to at start, or None for older sessions."""
    data = _binding(session_id)
    return data if isinstance(data.get("store"), str) else None


def _binding(session_id: str) -> dict[str, str]:
    path = _store_path(session_id)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _write_binding(session_id: str, data: dict[str, str]) -> None:
    path = _store_path(session_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(data, file)


def active_sessions(since_seconds: float = 3600, now: float | None = None) -> list[str]:
    """Return the stores of sessions with hook activity in the last hour ("local" or a URL)."""
    directory = state_dir() / "sessions"
    if not directory.exists():
        return []
    cutoff = (now if now is not None else time.time()) - since_seconds
    stores = []
    for spool in directory.glob("*.jsonl"):
        if spool.stat().st_mtime < cutoff:
            continue
        bound = directory / spool.name.replace(".jsonl", ".store.json")
        try:
            data = json.loads(bound.read_text(encoding="utf-8"))
            stores.append(str(data.get("store", "unknown")))
        except (FileNotFoundError, json.JSONDecodeError):
            stores.append("unknown")
    return stores
