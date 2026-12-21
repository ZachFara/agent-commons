"""The one mechanism every push path uses to put entries in front of an agent (MIT-950).

A path (a failed command, an install, an edit...) hands over a cue; `decide_injection` finds
matching entries, applies the path's threshold and the session's limits, renders what is
left, and logs a retrieval for each entry it chose, including ones the holdout withheld.
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal
from uuid import UUID

from commons.domain.commands import planned_install
from commons.domain.errors import NotFoundError
from commons.domain.injection import Cue, InjectionConfig, PushPath, clip, injection_config
from commons.domain.models import HOOK_HARNESS, Agent
from commons.domain.search import CHARS_PER_TOKEN, SearchHit, SearchRequest
from commons.privacy.error_signatures import error_signature
from commons.privacy.redaction import scrub
from commons.service import agent_text, events
from commons.service.environments import find_shared, shared_hits
from commons.service.identity import current_key, current_model, current_reporter, test_traffic
from commons.service.rates import limit
from commons.store.connection import Connection
from commons.store.injection_settings import (
    clear_injection,
    injection_settings,
    set_injection,
    stored_injection,
)
from commons.store.prompt_versions import prompt_version_id
from commons.store.reporters import find_reporter
from commons.store.retrievals import (
    Push,
    Pushed,
    PushLog,
    pushed_in_task,
    record_pushes,
    still_failing_pushes,
)
from commons.store.search import anchored_hits, entry_hits, library_hits, signature_hits
from commons.store.searches import Searcher, privacy_mode
from commons.store.task_events import (
    last_command_run,
    still_failing,
    task_for_session,
    task_retrievals,
)

CANDIDATES = 10  # hits considered per cue, before the path's threshold and the limits
_RECORD_CHARS = 60  # "helped 7 of 9 times on <library> <version>"
_TITLE_CHARS = 80  # an entry's title in the SessionStart index: its symptom, clipped
# An edit's path is untrusted: its suffixes all go to SQL, so keep their number and size bounded.
MAX_EDIT_PATH_PARTS = 16


@dataclass(frozen=True)
class Injection:
    """The text to put in the agent's context, and the entries it shows."""

    text: str
    entry_ids: tuple[UUID, ...]


def store_injection(conn: Connection) -> InjectionConfig:
    """Return a hosted store's injection config for the calling reporter (MIT-1039).

    The operator's settings (`commons admin injection`) over the design's defaults; a client's
    own config may only narrow it.
    """
    return injection_config(injection_settings(conn, current_reporter(conn)))


def configure_store_injection(
    conn: Connection, pseudonym: str | None, injection: dict[str, object] | None
) -> dict[str, object] | None:
    """Set (or with None clear) the deployment's or one reporter's injection config.

    Return what is stored now. Refuses what a push would refuse, so a stored config always
    parses; the holdout stays on (a 0 runs at the default rate).
    """
    reporter_id = _settings_owner(conn, pseudonym)
    if injection is None:
        clear_injection(conn, reporter_id)
    else:
        injection_config(injection)
        set_injection(conn, reporter_id, injection)
    actor = current_key()
    events.event(
        "admin_action",
        severity="NOTICE",
        action="injection",
        ok=True,
        result=f"{'cleared' if injection is None else 'set'} for {pseudonym or 'the deployment'}",
        key_id=None if actor is None else str(actor),
    )
    return stored_injection(conn, reporter_id)


def stored_store_injection(conn: Connection, pseudonym: str | None) -> dict[str, object] | None:
    """Return the deployment's (None) or one reporter's stored injection config, if set."""
    return stored_injection(conn, _settings_owner(conn, pseudonym))


def _settings_owner(conn: Connection, pseudonym: str | None) -> UUID | None:
    if pseudonym is None:
        return None
    if (reporter_id := find_reporter(conn, pseudonym)) is None:
        msg = f"No reporter {pseudonym!r}."
        raise NotFoundError(msg)
    return reporter_id


def held_out(task_id: UUID, entry_id: UUID, rate: float) -> bool:
    """Whether the holdout withholds this entry, by a draw replays of the session repeat."""
    seed = hashlib.sha256(f"{task_id}:{entry_id}".encode()).digest()
    return int.from_bytes(seed[:8]) / 2**64 < rate


_PLACEHOLDER = re.compile(r"<\w+>")  # what message_template put in place of literal values


def error_cue(path: PushPath, output: str) -> Cue | None:
    """Return a failure path's cue for an output, or None if it shows no error.

    The output's error signature: its hash, and its type, template and library as the text to
    match. The hooks and `commons inject` both build it here, so a preview matches as they do.
    """
    found = error_signature(output)
    if found is None:
        return None
    template = _PLACEHOLDER.sub(" ", found.message_template)
    query = " ".join(part for part in (found.error_type, template, found.library) if part)
    return Cue(path, query, signature=found.hash, error_type=found.error_type)


def inject_for_session(
    conn: Connection, session_id: str, cue: Cue, config: InjectionConfig
) -> Injection | None:
    """Decide an injection for the caller's task in this session; None if it has no task."""
    task_id = task_for_session(conn, session_id, current_reporter(conn))
    return None if task_id is None else decide_injection(conn, task_id, cue, config)


def decide_injection(
    conn: Connection, task_id: UUID, cue: Cue, config: InjectionConfig
) -> Injection | None:
    """Return what to inject for the cue, or None, logging a retrieval per chosen entry.

    Steps: the path's switch; candidates (as `search` finds them, or the path's own); the
    path's minimum score; entries already shown this session; risky entries skipped or shown
    as warnings; the session's token budget and the per-injection cap; then the holdout.
    Compaction and Stop take their cue from the store, not the hook (MIT-953): what earlier
    pushes showed, and the error of the check still failing.
    """
    if not config.paths[cue.path].enabled:
        return None
    with conn.transaction():
        limit(conn, "search")  # a push searches like `search`, so a key's pushes count too
        found = _still_failing_cue(conn, task_id) if cue.path == "stop" else cue
        has_cue = found is not None and (found.query.strip() or found.path == "compaction")
        pushes = _pushes(conn, task_id, found, config) if found and has_cue else []
    shown = {push.hit.entry_id: piece for push, piece in pushes if push.injected}
    if not shown:
        return None
    return Injection(text=_compose(cue.path, list(shown.values())), entry_ids=tuple(shown))


def _pushes(
    conn: Connection, task_id: UUID, cue: Cue, config: InjectionConfig
) -> list[tuple[Push, str]]:
    """Choose and fit the cue's entries, and log a retrieval for each."""
    request = SearchRequest(cue.query, task_id, cue.environment, CANDIDATES)
    pushed = pushed_in_task(conn, task_id)
    if cue.signature in pushed.signatures:
        return []  # the agent was already shown what this failure matches (MIT-951)
    seen = _seen(conn, task_id, cue.path, pushed, config)
    min_score = config.paths[cue.path].min_score
    chosen = [
        (hit, check)
        for hit, check in _candidates(conn, request, cue)
        if _eligible(hit, min_score, seen, config)
    ]
    pushes = _fit(chosen, pushed.tokens, task_id, config, cue.path)
    if pushes:
        cue_log = PushCue(request.task_id, cue.path, request.query, cue.signature)
        log_pushes(conn, cue_log, [push for push, _ in pushes])
    return pushes


def _still_failing_cue(conn: Connection, task_id: UUID) -> Cue | None:
    """Return the Stop pointer's cue: the error signature of the check still failing, if any."""
    failing = still_failing(conn, task_id)
    if failing is None:
        return None
    error_type, template = (failing.signature.get(k) for k in ("error_type", "message_template"))
    query = " ".join(part for part in (error_type, template) if isinstance(part, str))
    return Cue("stop", query, check=failing.key) if query.strip() else None


Candidate = tuple[SearchHit, UUID | None]  # a hit, and the failed command run that cued it


def _candidates(conn: Connection, request: SearchRequest, cue: Cue) -> list[Candidate]:
    """Hits for the cue: re-injections after a compaction, the repo's libraries, or a search."""
    if cue.path == "compaction":
        pushes = still_failing_pushes(conn, request.task_id)
        hits = entry_hits(conn, [entry for entry, _ in pushes])
        kept = [(hits[entry], check) for entry, check in pushes if entry in hits]
        shared = shared_hits(conn, [hit for hit, _ in kept])  # MIT-970 k rule, as in search
        return [(hit, check) for hit, (_, check) in zip(shared, kept, strict=True)]
    if cue.path == "session_index":
        libraries = (cue.environment or {}).get("libraries")
        found = library_hits(conn, libraries) if isinstance(libraries, dict) else []
        found = shared_hits(conn, found)  # MIT-970 k rule, as in search
    elif cue.path in {"install", "edit"}:
        found = shared_hits(conn, _anchored(conn, cue))  # MIT-970 k rule, as in search
    else:
        found = find_shared(conn, request)  # MIT-970 k rule, ranked before the cut (MIT-984)
        found = _signature_first(conn, request, found, cue.signature)
    check = None if cue.check is None else last_command_run(conn, request.task_id, cue.check)
    return [(hit, check) for hit in found]


def _anchored(conn: Connection, cue: Cue) -> list[SearchHit]:
    """Entries tied to an action (MIT-952), with the repo's declared versions in `environment`.

    An install's cue is its command key: entries anchored to that command, or to a package it
    installs (at the requested version). An edit's is the file's repo-relative path, matched
    against file anchors as any of its trailing parts: `alembic.ini` matches
    `server/alembic.ini`. Only the last MAX_EDIT_PATH_PARTS parts count (MIT-998).
    """
    libraries = (cue.environment or {}).get("libraries")
    versions = dict(libraries) if isinstance(libraries, dict) else {}
    if cue.path == "edit":
        parts = PurePosixPath(cue.query.strip()).parts[-MAX_EDIT_PATH_PARTS:]
        files = ["/".join(parts[start:]) for start in range(len(parts))]
        return anchored_hits(conn, versions, files=files)
    planned = planned_install(cue.query)
    packages = {} if planned is None else planned.packages
    versions.update({name: version for name, version in packages.items() if version})
    return anchored_hits(conn, versions, packages=list(packages), commands=[cue.query.strip()])


def _seen(
    conn: Connection, task_id: UUID, path: PushPath, pushed: Pushed, config: InjectionConfig
) -> frozenset[UUID]:
    """Entries this path must not show again in the task.

    Compaction exists to show entries again. The Stop pointer names only entries the agent has
    not seen at all, pushed or searched, whatever the once-per-session setting.
    """
    if path == "compaction":
        return frozenset()
    if path == "stop":
        return frozenset(item.entry_id for item in task_retrievals(conn, task_id))
    return pushed.entries if config.once_per_entry_per_session else frozenset()


def _fit(
    chosen: list[Candidate], spent: int, task_id: UUID, config: InjectionConfig, path: PushPath
) -> list[tuple[Push, str]]:
    """Render hits in order while they fit the session's budget, up to the path's cap.

    Each is charged as if it were shown alone. The holdout comes last, so a withheld entry is
    one that would have been shown. A risky entry is shown only as a warning, which is never
    held out, so it makes no draw (MIT-958).
    """
    cap = config.session_index_size if path == "session_index" else config.max_entries_per_injection
    fitted: list[tuple[Push, str]] = []
    for hit, check in chosen:
        if len(fitted) == cap:
            break
        piece = _piece(path, hit)
        tokens = round(len(_compose(path, [piece])) / CHARS_PER_TOKEN)
        if spent + tokens > config.session_token_budget:
            continue
        spent += tokens
        rate = None if hit.risks else config.holdout_rate
        injected = rate is None or not held_out(task_id, hit.entry_id, rate)
        push = Push(
            hit=hit, tokens=tokens, injected=injected, holdout_rate=rate, check_event_id=check
        )
        fitted.append((push, piece))
    return fitted


def _signature_first(
    conn: Connection, request: SearchRequest, hits: list[SearchHit], signature: str | None
) -> list[SearchHit]:
    """Put entries with the failure's error signature first, as full matches; then text hits.

    The failure cue is the top fixes for the error signature (the note's Querying section), so
    they are found by the stored signature, whatever the entry's wording (MIT-1043), among the
    entries search would match the cue's language and text to at all.
    """
    if signature is None:
        return hits
    # MIT-970 k rule, as in search
    exact = shared_hits(conn, signature_hits(conn, request, signature))
    ids = {hit.entry_id for hit in exact}
    return exact + [hit for hit in hits if hit.entry_id not in ids]


def _piece(path: PushPath, hit: SearchHit) -> str:
    """One entry's part of the text: its id (Stop), id and title (the index), or the entry."""
    if path == "stop":
        return str(hit.entry_id)
    if path == "session_index":
        title = clip(hit.symptom, _TITLE_CHARS)
        return agent_text.SESSION_INDEX_ITEM.format(entry_id=hit.entry_id, title=title)
    return render(hit)


def _compose(path: PushPath, pieces: list[str]) -> str:
    """Return the text shown for these entries: a pointer line, an index line, or one each."""
    templates = agent_text.injection_templates(agent_text.variant())
    if path == "stop":
        return templates["stop"].format(count=len(pieces), ids=", ".join(pieces))
    if path == "session_index":
        return templates["session_index"].format(titles="; ".join(pieces))
    return "\n".join(pieces)


def _eligible(
    hit: SearchHit, min_score: float, seen: frozenset[UUID], config: InjectionConfig
) -> bool:
    """Whether a hit is approved, over the path's threshold, not yet shown, and safe to show.

    Search also returns retired entries to callers below their fix version (decision 0026);
    a push injects only approved entries, so those are left to `search` (MIT-941 push §3).
    Search only demotes an entry for another major version of a library the caller has
    (`version_factor`); a push skips it (MIT-951).
    """
    return (
        hit.fixed_in is None
        and hit.version_factor >= 1.0
        and hit.score >= min_score
        and hit.entry_id not in seen
        and not (hit.risks and config.risky == "skip")
    )


@dataclass(frozen=True)
class PushCue:
    """Where a push's retrievals go: its task, the path that fired and the text it saw."""

    task_id: UUID
    path: PushPath | Literal["fallback"]
    text: str
    signature: str | None = None  # the error signature hash a failure push answered


def log_pushes(conn: Connection, cue: PushCue, pushes: list[Push]) -> None:
    """Write one retrieval per entry a push chose, held out or not."""
    reporter_id = current_reporter(conn)
    searcher = Searcher(
        reporter_id=reporter_id,
        model_id=current_model(conn, None),  # Stop sets the task's observed model on its rows
        prompt_version_id=None,
        excluded=test_traffic(),  # a test key's retrievals never count (decision 0030)
        agent=Agent(HOOK_HARNESS),
    )
    version_id = prompt_version_id(conn, agent_text.injection_version())
    if version_id is None:
        msg = "the injection templates have no version"
        raise RuntimeError(msg)
    # The cue is local session text, so like a doc lookup's query it is kept only in full_trace.
    full = privacy_mode(conn, reporter_id, cue.task_id) == "full_trace"
    query = scrub(cue.text) if full else None
    log = PushLog(cue.task_id, cue.path, query, version_id, cue.signature)
    record_pushes(conn, log, pushes, searcher)


def render(hit: SearchHit) -> str:
    """Render one entry for the agent, at most MAX_INJECTED_ENTRY characters.

    A risky entry (decision 0029) is never phrased as a suggestion, only as a warning.
    """
    short_id = str(hit.entry_id)[:8]
    # The templates end each field with a full stop.
    texts = {name: " ".join(text.split()).rstrip(".") for name, text in _texts(hit).items()}
    templates = agent_text.injection_templates(agent_text.variant())
    if hit.risks:
        risks = clip(", ".join(hit.risks), _RECORD_CHARS * 2)
        template, fields = templates["warning"], {"risks": risks}
        texts = {"fix": texts["fix"]}
    else:
        template, fields = templates["entry"], {"record": _record(hit)}
    frame = template.format(
        short_id=short_id, entry_id=hit.entry_id, **fields, **dict.fromkeys(texts, "")
    )
    clipped = _share(texts, agent_text.MAX_INJECTED_ENTRY - len(frame))
    return template.format(short_id=short_id, entry_id=hit.entry_id, **fields, **clipped)


def _texts(hit: SearchHit) -> dict[str, str]:
    return {"symptom": hit.symptom, "cause": hit.cause, "fix": hit.fix}


def _share(texts: dict[str, str], room: int) -> dict[str, str]:
    """Clip the texts to `room` characters in all, shortest first, so short ones stay whole."""
    shared: dict[str, str] = {}
    for left, (name, text) in enumerate(sorted(texts.items(), key=lambda item: len(item[1]))):
        shared[name] = clip(text, room // (len(texts) - left))
        room -= len(shared[name])
    return shared


def _record(hit: SearchHit) -> str:
    """How the entry has held up, and where: `helped 7 of 9 times on jinja2 3.1`."""
    if hit.used_outcomes:
        record = f"helped {hit.successes} of {hit.used_outcomes} times"
    else:
        record = "no outcomes yet"
    libraries = hit.environment.get("libraries")
    if isinstance(libraries, dict) and libraries:
        name, version = next(iter(libraries.items()))
        record = f"{record} on {name} {version}"
    return clip(record, _RECORD_CHARS)
