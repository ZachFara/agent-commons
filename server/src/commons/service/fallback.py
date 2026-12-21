"""The fallback on a miss (MIT-966): when Commons has nothing for a failure, ask outside.

A failure path whose cue matched no entry hands it here. The error is routed by kind
(`domain/fallback.py`): runtime, build and environment errors go to the package's GitHub
issues and release notes, API errors to Context7 when `fallback.context7` is on. A cheap model
summarizes what came back in its own words; the summary is stored as a provisional pending
entry (shown by this path only, never by search) and injected on the `fallback` path, labeled
as unverified outside info. Each error signature is looked up once and cached in the store.
After enough helpful credited verdicts from enough reporters the entry joins the review queue.

What may leave the machine follows the session's privacy mode (MIT-992): nothing in local
mode, and in entry mode only the error line's common words and public names, about a package
on the public list.
A hosted server keeps each reporter's lookups apart and looks them up again after EXPIRE, so
one client's error text never plants an entry that other tenants are shown.
"""

import hashlib
import os
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx2

from commons.domain.entries import Proposal, validate_proposal
from commons.domain.errors import InvalidInputError, NotInitializedError
from commons.domain.fallback import (
    LANGUAGE_OF,
    ErrorKind,
    FallbackConfig,
    Finding,
    Package,
    Summary,
    fallback_config,
    find_package,
    parse_summary,
    route,
    search_terms,
    signature_key,
)
from commons.domain.injection import Cue, InjectionConfig, clip
from commons.domain.search import CHARS_PER_TOKEN, SearchHit, SearchRequest
from commons.privacy.environment import generalize_terms, package_name, term_roots
from commons.privacy.redaction import redact_proposal, scrub
from commons.privacy.risks import scan_proposal
from commons.service import agent_text
from commons.service.fallback_sources import (
    Ctx7,
    RateLimitedError,
    docs,
    issues,
    registry,
    release_notes,
    run_ctx7,
)
from commons.service.identity import current_model, current_reporter, is_hosted, read_config
from commons.service.injection import CANDIDATES, Injection, PushCue, held_out, log_pushes
from commons.store.connection import Connection
from commons.store.entries import insert_entry, set_risk_report
from commons.store.environments import known_packages
from commons.store.fallback import (
    Answer,
    cached_lookup,
    live_answer,
    make_provisional,
    promote_earned,
    record_lookup,
)
from commons.store.prompt_versions import prompt_version_id
from commons.store.retrievals import Push, pushed_in_task
from commons.store.search import entry_hits, find_entries
from commons.store.searches import privacy_mode
from commons.store.task_events import task_for_session

SUMMARIZER_MODEL = "claude-haiku-5-5"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
TIMEOUT = 8.0  # seconds per outside request; the hook waits on these
RECHECK = timedelta(days=7)  # a lookup that found nothing is tried again after this
EXPIRE = timedelta(days=30)  # on a hosted server, a lookup's answer is looked up again after this
FALLBACK_PATHS = ("failure", "test_output")  # the paths whose cue is an error
SOURCE_LABELS = {"github_issue": "GitHub issue", "changelog": "release notes", "docs": "docs"}


@dataclass(frozen=True)
class Fallback:
    """What a lookup needs to reach outside: settings, keys and the means to call out."""

    config: FallbackConfig
    anthropic_key: str
    transport: httpx2.BaseTransport | None = None  # tests replay recorded responses
    run: Ctx7 = run_ctx7


def _config() -> FallbackConfig:
    try:
        return fallback_config(read_config().get("fallback"))
    except NotInitializedError:  # a hosted server or CI may have no local config
        return FallbackConfig()


def configured() -> Fallback | None:
    """Return the fallback as this machine's config and environment set it; None when off.

    It needs ANTHROPIC_API_KEY for the summarizer: without a summary nothing is shown, since
    raw outside text never is. GitHub is searched without a token, at 10 searches a minute
    (`fallback_sources` says why).
    """
    config = _config()
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not config.enabled or not key:
        return None
    return Fallback(config, key)


def fallback_for_session(
    conn: Connection, session_id: str, cue: Cue, config: InjectionConfig
) -> Injection | None:
    """Inject the fallback for a miss in this session's task; None if off or nothing found."""
    fallback = configured()
    if fallback is None or cue.path not in FALLBACK_PATHS:
        return None
    task_id = task_for_session(conn, session_id, current_reporter(conn))
    return None if task_id is None else fallback_injection(conn, task_id, cue, config, fallback)


@dataclass(frozen=True)
class Miss:
    """A failure no entry matched: its kind, its package and what of it may leave the machine."""

    kind: ErrorKind
    package: Package
    terms: str
    signature: str


def classify(cue: Cue) -> Miss | None:
    """Route the cue's error; None if it is neither kind or points at no package."""
    error = scrub(cue.query)
    kind, package, terms = route(error), find_package(error, cue.environment), search_terms(error)
    if kind is None or package is None or not terms:
        return None
    return Miss(kind, package, terms, signature_key(kind, package, terms))


def fallback_injection(
    conn: Connection, task_id: UUID, cue: Cue, config: InjectionConfig, fallback: Fallback
) -> Injection | None:
    """Look the miss up outside (or in the cache) and inject the summary, logging it."""
    on = cue.path in FALLBACK_PATHS and config.paths[cue.path].enabled
    miss = classify(cue) if on else None
    if miss is None or (miss.kind == "api" and not fallback.config.context7):
        return None
    miss = _leaving(conn, task_id, miss)
    # A match held out or already shown is not a miss, and the holdout must stay clean.
    if miss is None or _commons_matches(conn, task_id, cue, config):
        return None
    entry_id = _entry_for(conn, task_id, miss, fallback)
    if entry_id is None:
        return None
    return _push(conn, PushCue(task_id, "fallback", cue.query), entry_id, config)


def _leaving(conn: Connection, task_id: UUID, miss: Miss) -> Miss | None:
    """Return the miss as it may leave the machine, or None if it may not (DESIGN.md §6).

    It follows the session's privacy mode. Local mode sends nothing. Entry mode sends only
    generalized text: the package must be on the public list (`commons admin
    refresh-packages`), and so must every name the error line carries, or that name stays
    home. Full trace sends the scrubbed error line as it is.
    """
    mode = privacy_mode(conn, current_reporter(conn), task_id)
    if mode != "entry":
        return miss if mode == "full_trace" else None
    name = package_name(miss.package.name)
    known = known_packages(conn, term_roots(miss.terms) | {name})
    terms = generalize_terms(miss.terms, known)
    return replace(miss, terms=terms) if name in known and terms else None


def _commons_matches(conn: Connection, task_id: UUID, cue: Cue, config: InjectionConfig) -> bool:
    """Whether an entry passes the path's threshold, whatever the session's limits did to it."""
    request = SearchRequest(cue.query, task_id, cue.environment, CANDIDATES)
    threshold = config.paths[cue.path].min_score
    return any(h.fixed_in is None and h.score >= threshold for h in find_entries(conn, request))


def _entry_for(conn: Connection, task_id: UUID, miss: Miss, fallback: Fallback) -> UUID | None:
    signature = _cache_key(conn, miss)
    cached = cached_lookup(conn, signature)
    if cached is not None:
        keep = RECHECK if cached.entry_id is None else EXPIRE if is_hosted() else None
        if keep is None or datetime.now(UTC) - cached.checked_at < keep:
            return cached.entry_id
    try:
        found = look_up(miss, fallback)
    except (httpx2.HTTPError, RateLimitedError, ValueError):
        return None  # an outage or a rate limit is not cached: the next miss tries again
    with conn.transaction():
        answer = None
        if found is not None and (entry_id := _store(conn, task_id, miss, *found)):
            answer = Answer(entry_id, found[0].finding.source, found[0].finding.url)
        package = f"{miss.package.ecosystem}:{miss.package.name}"
        record_lookup(conn, signature, miss.kind, package, answer)
    return None if answer is None else answer.entry_id


def _cache_key(conn: Connection, miss: Miss) -> str:
    """Return the miss's signature; on a hosted server, the requesting reporter's own copy."""
    if not is_hosted():
        return miss.signature
    return hashlib.sha256(f"{miss.signature}\n{current_reporter(conn)}".encode()).hexdigest()


def look_up(miss: Miss, fallback: Fallback) -> tuple[Summary, str] | None:
    """Ask the miss's sources and the summarizer: the summary and the version it is about.

    Raises httpx2.HTTPError or RateLimitedError when a source fails.
    """
    with httpx2.Client(
        transport=fallback.transport,
        timeout=TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": "agent-commons-fallback"},
    ) as http:
        found = registry(http, miss.package)
        if found is None:
            return None
        findings: list[Finding] = []
        if miss.kind == "api":
            findings = [f for f in [docs(fallback.run, miss.package, miss.terms)] if f]
        elif found.repo is not None:
            notes = release_notes(http, found.repo, miss.package)
            findings = issues(http, found.repo, miss.terms)
            findings += [notes] if notes else []
        if not findings:
            return None
        answer = summarize(http, fallback.anthropic_key, summarizer_request(miss.terms, findings))
    summary = parse_summary(answer, findings, miss.package) if answer else None
    version = miss.package.installed or found.latest
    return None if summary is None or version is None else (summary, version)


def summarizer_request(error: str, findings: list[Finding]) -> str:
    """Build the summarizer's user turn: the error and each source, fenced so none breaks out."""
    sources = "\n\n".join(
        agent_text.FALLBACK_SOURCE.format(
            n=number, kind=finding.source, title=_fenced(finding.title), text=_fenced(finding.text)
        )
        for number, finding in enumerate(findings, start=1)
    )
    return agent_text.FALLBACK_REQUEST.format(error=_fenced(error), sources=sources)


def _fenced(text: str) -> str:
    return text.replace("<", "\u2039").replace(">", "\u203a")


def summarize(http: httpx2.Client, key: str, request: str) -> str | None:
    """Ask the summarizer model; its text, or None if it gave none."""
    response = http.post(
        ANTHROPIC_URL,
        headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
        json={
            "model": SUMMARIZER_MODEL,
            "max_tokens": 400,
            "system": agent_text.FALLBACK_SUMMARIZER,
            "messages": [{"role": "user", "content": request}],
        },
    )
    response.raise_for_status()
    blocks = response.json().get("content") or []
    text = "".join(
        str(block.get("text", ""))
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
    )
    return text or None


def _store(
    conn: Connection, task_id: UUID, miss: Miss, summary: Summary, version: str
) -> UUID | None:
    """Store the summary as a provisional pending entry; None if it is risky or malformed."""
    finding = summary.finding
    proposal = Proposal(
        symptom=miss.terms,
        environment={
            "libraries": {miss.package.name: version},
            "fallback": {"source": finding.source, "url": finding.url},
        },
        cause=summary.cause,
        fix=summary.fix,
        domains=(LANGUAGE_OF[miss.package.ecosystem], miss.package.name[:64]),
        repro=None,
        task_id=task_id,
        docs_say=summary.docs_say,
    )
    try:
        validate_proposal(proposal)
    except InvalidInputError:
        return None
    redacted, redaction_report = redact_proposal(proposal)
    redacted, risk_report = scan_proposal(redacted)
    if risk_report.get("findings"):
        return None  # a summary that reads as risky is never stored or shown
    entry_id = insert_entry(
        conn,
        redacted,
        redaction_report,
        created_by=current_reporter(conn),
        created_by_model=current_model(conn, SUMMARIZER_MODEL),
        prompt_version_id=prompt_version_id(conn, agent_text.fallback_version()),
    )
    set_risk_report(conn, entry_id, risk_report)
    make_provisional(conn, entry_id)
    return entry_id


def _push(
    conn: Connection, cue: PushCue, entry_id: UUID, config: InjectionConfig
) -> Injection | None:
    """Inject the entry's summary within the session's limits; the holdout applies."""
    with conn.transaction():
        answer = live_answer(conn, entry_id)
        pushed = pushed_in_task(conn, cue.task_id)
        if answer is None or (config.once_per_entry_per_session and entry_id in pushed.entries):
            return None
        hit = entry_hits(conn, [entry_id])[entry_id]
        line = render_fallback(hit, answer)
        tokens = round(len(line) / CHARS_PER_TOKEN)
        if pushed.tokens + tokens > config.session_token_budget:
            return None
        rate = config.holdout_rate  # a summary, never a warning: the holdout always draws
        injected = not held_out(cue.task_id, entry_id, rate)
        log_pushes(conn, cue, [Push(hit=hit, tokens=tokens, injected=injected, holdout_rate=rate)])
    return Injection(text=line, entry_ids=(entry_id,)) if injected else None


def render_fallback(hit: SearchHit, answer: Answer) -> str:
    """Render a fallback summary for the agent, labeled as unverified outside info."""
    fields = {"source": SOURCE_LABELS[answer.source], "url": answer.url}
    frame = agent_text.FALLBACK_INJECTION.format(cause="", fix="", **fields)
    room = max(agent_text.MAX_INJECTED_ENTRY - len(frame), 0)
    cause = clip(hit.cause.rstrip("."), room // 3).rstrip(".")
    fix = clip(hit.fix.rstrip("."), room - len(cause)).rstrip(".")
    return agent_text.FALLBACK_INJECTION.format(cause=cause, fix=fix, **fields)


def promote(conn: Connection) -> list[UUID]:
    """Send fallback entries that earned it to the review queue (runs with `commons rank`)."""
    config = _config()
    return promote_earned(conn, config.promote_helpful, config.promote_reporters)
