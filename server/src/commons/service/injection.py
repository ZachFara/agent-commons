"""The one mechanism every push path uses to put entries in front of an agent (MIT-950).

A path (a failed command, an install, an edit...) hands over a cue; `decide_injection` finds
matching entries, applies the path's threshold and the session's limits, renders what is
left, and logs a retrieval for each entry it chose, including ones the holdout withheld.
"""

import hashlib
from dataclasses import dataclass, replace
from uuid import UUID

from commons.domain.injection import Cue, InjectionConfig, clip
from commons.domain.search import CHARS_PER_TOKEN, SearchHit, SearchRequest
from commons.privacy.error_signatures import error_signature
from commons.privacy.redaction import scrub
from commons.service import agent_text
from commons.service.environments import shared_hits
from commons.service.identity import current_model, current_reporter, test_traffic
from commons.store.connection import Connection
from commons.store.prompt_versions import prompt_version_id
from commons.store.retrievals import Push, PushLog, pushed_in_task, record_pushes
from commons.store.search import find_entries
from commons.store.searches import Searcher, privacy_mode
from commons.store.task_events import task_for_session

CANDIDATES = 10  # hits considered per cue, before the path's threshold and the limits
_RECORD_CHARS = 60  # "helped 7 of 9 times on <library> <version>"


@dataclass(frozen=True)
class Injection:
    """The text to put in the agent's context, and the entries it shows."""

    text: str
    entry_ids: tuple[UUID, ...]


# Share of chosen entries the holdout withholds; 0 until the holdout's own ticket sets it.
HOLDOUT_RATE = 0.0


def held_out(task_id: UUID, entry_id: UUID) -> bool:
    """Whether the holdout withholds this entry, by a draw replays of the session repeat."""
    seed = hashlib.sha256(f"{task_id}:{entry_id}".encode()).digest()
    return int.from_bytes(seed[:8]) / 2**64 < HOLDOUT_RATE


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

    Steps: the path's switch; candidates as `search` finds them; the path's minimum score;
    entries already pushed this session; risky entries skipped or shown as warnings; the
    session's token budget and the per-injection cap; then the holdout.
    """
    setting = config.paths[cue.path]
    if not setting.enabled or not cue.query.strip():
        return None
    request = SearchRequest(cue.query, task_id, cue.environment, CANDIDATES)
    with conn.transaction():
        pushed = pushed_in_task(conn, task_id)
        hits = shared_hits(conn, find_entries(conn, request))  # MIT-970 k rule, as in search
        if cue.signature in pushed.signatures:
            hits = []  # the agent was already shown what this failure matches
        hits = _signature_first(hits, cue.signature)
        chosen = _choose(hits, setting.min_score, pushed.entries, config)
        pushes = _fit(chosen, pushed.tokens, task_id, config)
        if not pushes:
            return None
        _log(conn, request, cue, [push for push, _ in pushes])
    shown = {push.hit.entry_id: line for push, line in pushes if push.injected}
    if not shown:
        return None
    return Injection(text="\n".join(shown.values()), entry_ids=tuple(shown))


def _fit(
    hits: list[SearchHit], spent: int, task_id: UUID, config: InjectionConfig
) -> list[tuple[Push, str]]:
    """Render hits in order while they fit the session's budget, up to the per-injection cap.

    The holdout comes last, so a withheld entry is one that would have been shown.
    """
    fitted: list[tuple[Push, str]] = []
    for hit in hits:
        if len(fitted) == config.max_entries_per_injection:
            break
        line = render(hit)
        tokens = round(len(line) / CHARS_PER_TOKEN)
        if spent + tokens > config.session_token_budget:
            continue
        spent += tokens
        injected = not held_out(task_id, hit.entry_id)
        fitted.append((Push(hit=hit, tokens=tokens, injected=injected), line))
    return fitted


def _signature_first(hits: list[SearchHit], signature: str | None) -> list[SearchHit]:
    """Put hits whose symptom has the failure's error signature first, as full matches.

    shortcut: the signature is computed from each text candidate's symptom, so an entry the
    text match misses is missed; look it up by an indexed entry column once entries keep one.
    """
    if signature is None:
        return hits
    exact = [
        replace(hit, relevance=1.0)
        for hit in hits
        if (found := error_signature(hit.symptom)) is not None and found.hash == signature
    ]
    ids = {hit.entry_id for hit in exact}
    return sorted(exact, key=lambda hit: hit.score, reverse=True) + [
        hit for hit in hits if hit.entry_id not in ids
    ]


def _choose(
    hits: list[SearchHit], min_score: float, seen: frozenset[UUID], config: InjectionConfig
) -> list[SearchHit]:
    """Approved hits over the path's threshold, not yet pushed this session, and safe to show.

    Search also returns retired entries to callers below their fix version (decision 0026);
    a push injects only approved entries, so those are left to `search` (MIT-941 push §3).
    Search only demotes an entry for another major version of a library the caller has
    (`version_factor`); a push skips it (MIT-951).
    """
    return [
        hit
        for hit in hits
        if hit.fixed_in is None
        and hit.version_factor >= 1.0
        and hit.score >= min_score
        and not (config.once_per_entry_per_session and hit.entry_id in seen)
        and not (hit.risks and config.risky == "skip")
    ]


def _log(conn: Connection, request: SearchRequest, cue: Cue, pushes: list[Push]) -> None:
    reporter_id = current_reporter(conn)
    searcher = Searcher(
        reporter_id=reporter_id,
        model_id=current_model(conn, None),  # Stop sets the task's observed model on its rows
        prompt_version_id=None,
        excluded=test_traffic(),  # a test key's retrievals never count (decision 0030)
    )
    version_id = prompt_version_id(conn, agent_text.injection_version())
    if version_id is None:
        msg = "the injection templates have no version"
        raise RuntimeError(msg)
    # The cue is local session text, so like a doc lookup's query it is kept only in full_trace.
    full = privacy_mode(conn, reporter_id, request.task_id) == "full_trace"
    query = scrub(request.query) if full else None
    log = PushLog(request.task_id, cue.path, query, version_id, cue.signature)
    record_pushes(conn, log, pushes, searcher)


def render(hit: SearchHit) -> str:
    """Render one entry for the agent, at most MAX_INJECTED_ENTRY characters.

    A risky entry (decision 0029) is never phrased as a suggestion, only as a warning.
    """
    short_id = str(hit.entry_id)[:8]
    # The templates end each field with a full stop.
    texts = {name: " ".join(text.split()).rstrip(".") for name, text in _texts(hit).items()}
    if hit.risks:
        risks = clip(", ".join(hit.risks), _RECORD_CHARS * 2)
        template, fields = agent_text.INJECTION_WARNING, {"risks": risks}
        texts = {"fix": texts["fix"]}
    else:
        template, fields = agent_text.INJECTION_ENTRY, {"record": _record(hit)}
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
