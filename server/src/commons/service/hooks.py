"""What the store records for Claude Code hooks (DESIGN.md §5, decision 0016).

These run where the database is: in the hook process locally, on the server when hosted.
Everything that reads the user's machine (spool, transcript) is in `hook_client`.
"""

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from commons.domain.commands import KEY_VERSION
from commons.domain.errors import NotPermittedError
from commons.domain.event_rule import judge
from commons.domain.holdout import holdout_check
from commons.domain.observations import DocLookup, TaskCost
from commons.domain.outcomes import ObservedRun, merge_observation
from commons.domain.prompts import PromptVersion
from commons.domain.recoveries import (
    CaptureConfig,
    TaskEvent,
    capture_record,
    detect_episodes,
)
from commons.domain.survival import SurvivalVerdict
from commons.domain.usage import ArtifactFrequencies, UseObservation, count_artifacts
from commons.privacy.command_runs import shared_command_run
from commons.privacy.doc_lookup_log import doc_lookup_record
from commons.privacy.error_signatures import NORMALIZER_VERSION, shared_signature
from commons.privacy.test_ids import shared_test_run
from commons.service.agent_text import TURN_NUDGES, capture_version, turn_nudge_setting
from commons.service.identity import current_reporter, is_hosted, test_traffic
from commons.service.ranking import rank, ranking_is_stale
from commons.store.connection import Connection
from commons.store.doc_lookups import record_doc_lookup
from commons.store.entries import approved_fixes
from commons.store.models import model_id
from commons.store.outcomes import (
    locked_outcome,
    save_event_rule,
    save_holdout_check,
    save_outcome,
    save_survival,
    set_cost,
    set_quote_match,
    set_used,
)
from commons.store.prompt_versions import prompt_version_id
from commons.store.recoveries import (
    record_capture_config,
    save_abandoned,
    save_recoveries,
    task_history,
)
from commons.store.reporters import hash_key
from commons.store.searches import privacy_mode
from commons.store.task_events import (
    TaskRetrieval,
    acted_in_turn,
    add_task_event,
    end_turn,
    set_task_model,
    task_for_session,
    task_retrievals,
    test_runs,
)
from commons.store.tasks import drop_to_entry, start_task


def session_start(
    conn: Connection, session_id: str, model: str | None, *, prompt: PromptVersion | None = None
) -> UUID:
    """Create or resume the calling reporter's task for this session; return its id.

    `prompt` is the hook version the client shows (MIT-609); hosted clients older than it
    send none. A test key's task records none, so it never counts (decision 0030).
    Re-ranks if snapshots are over a day old (decision 0017), so neither mode needs a
    scheduler; ranking is fast at this scale.
    """
    with conn.transaction():
        reporter = current_reporter(conn)
        model_row = model_id(conn, model) if model else None
        hook_row = None if test_traffic() else prompt_version_id(conn, prompt)
        task_id = start_task(conn, session_id, reporter, model_row, hook_row)
        if task_id is None:
            msg = "That session belongs to another reporter."
            raise NotPermittedError(msg)
    if ranking_is_stale(conn):
        rank(conn)
    return task_id


def record_tool_use(
    conn: Connection,
    session_id: str,
    test_run: dict[str, object] | None,
    file_change: dict[str, object] | None,
    doc_lookup: DocLookup | None = None,
    command_run: dict[str, object] | None = None,
) -> None:
    """Store derived observations of one tool call; ignore sessions we have no task for.

    Test ids and command keys are kept as the task's privacy mode allows, whatever the client
    sent (MIT-983): outside full_trace as hashes keyed with the reporter's secret, unless the
    client already keyed them. A command run's description is the agent's own words: it and
    its hash are kept only in full_trace.
    """
    with conn.transaction():
        reporter = current_reporter(conn)
        task_id = task_for_session(conn, session_id, reporter)
        if task_id is None:
            return
        mode = privacy_mode(conn, reporter, task_id)
        if test_run is not None:
            shared = shared_test_run(test_run, mode, hash_key(conn, reporter))
            # A hosted store keeps a signature as the mode lets it leave, from older clients too.
            if is_hosted() and isinstance(found := shared.get("error_signature"), dict):
                shared["error_signature"] = shared_signature(found, mode)
            add_task_event(conn, task_id, "test_run", shared)
        if file_change is not None:
            add_task_event(conn, task_id, "file_change", file_change)
        if doc_lookup is not None:
            record = doc_lookup_record(doc_lookup, task_id, mode)
            # A test key's lookups never count (decision 0030).
            record_doc_lookup(conn, record, reporter, excluded=test_traffic())
        if command_run is not None:
            shared = shared_command_run(command_run, mode, hash_key(conn, reporter))
            add_task_event(conn, task_id, "command_run", shared)


def record_env_change(conn: Connection, session_id: str, change: dict[str, object]) -> None:
    """Store that a Bash call changed the environment (MIT-1033), before its command run."""
    with conn.transaction():
        task_id = task_for_session(conn, session_id, current_reporter(conn))
        if task_id is not None:
            add_task_event(conn, task_id, "env_change", change)


def session_drops_to_entry(conn: Connection, session_id: str) -> None:
    """Record the caller's full_trace session as entry mode: it touched others' code (MIT-1026).

    Only ever lowers the mode, so a client can't raise a task to full_trace this way.
    """
    with conn.transaction():
        task_id = task_for_session(conn, session_id, current_reporter(conn))
        if task_id is not None:
            drop_to_entry(conn, task_id)


def record_prompt(conn: Connection, session_id: str, prompt: dict[str, object]) -> None:
    """Record a submitted prompt (its hash and time) as a task-segment boundary (MIT-953).

    The prompt's text never reaches a task event, in any privacy mode.
    """
    with conn.transaction():
        task_id = task_for_session(conn, session_id, current_reporter(conn))
        if task_id is not None:
            add_task_event(conn, task_id, "prompt", prompt)


def retrievals_to_judge(conn: Connection, session_id: str) -> list[TaskRetrieval]:
    """Return the entries retrieved in this session's task, for the client to judge `used`."""
    task_id = task_for_session(conn, session_id, current_reporter(conn))
    return [] if task_id is None else task_retrievals(conn, task_id)


def record_survival(
    conn: Connection, session_id: str, retrieval_id: UUID, verdict: SurvivalVerdict
) -> bool:
    """Store a survival verdict on a retrieval of the caller's session; False if there is none.

    The hook client judges survival days after the session (model H), so the session's task
    and the retrieval in it are checked again here.
    """
    with conn.transaction():
        task_id = task_for_session(conn, session_id, current_reporter(conn))
        if task_id is None or retrieval_id not in {
            item.retrieval_id for item in task_retrievals(conn, task_id)
        }:
            return False
        save_survival(conn, retrieval_id, verdict)
    return True


@dataclass(frozen=True)
class StopResult:
    """What Stop recorded, which retrieved entries still lack a report, and what it observed."""

    task_id: UUID
    unreported: list[UUID]
    fixed_failing_tests: bool = False  # a failing test run followed later by a passing one
    searched: bool = False  # the task has at least one retrieval
    nudge: str | None = None  # the store's per-turn nudge, when it is on (decision 0034)
    fixed_test_ids: frozenset[str] = frozenset()  # test ids that failed, then passed (MIT-944)


def fixed_failing_tests(runs: list[ObservedRun]) -> bool:
    """Whether some test run failed and a later one passed."""
    first_failure = next((run.at for run in runs if run.exit_code != 0), None)
    return first_failure is not None and any(
        run.exit_code == 0 and run.at > first_failure for run in runs
    )


def fixed_test_ids(runs: list[ObservedRun]) -> frozenset[str]:
    """Return the test ids some run named failed and a later run named passed (MIT-944).

    Unlike `fixed_failing_tests`, a pass counts only for the ids it names, so a whole-suite
    pass after one test failed fixes that test only if its id is in the pass list.
    """
    failed: set[str] = set()
    fixed: set[str] = set()
    for run in runs:
        fixed |= failed & run.passed_tests
        failed |= run.failed_tests
    return frozenset(fixed)


@dataclass(frozen=True)
class TurnSeen:
    """What the Stop hook saw in the turn, besides `used`.

    With `paired` (decision 0036), a test run counts for a retrieval only if it came after
    the work that matched the fix. Hooks from before 0036 don't say when that was, so their
    turns are recorded unpaired, as before. `cost` is what the task cost after each
    retrieval; a retrieval it leaves out keeps the cost it had (hooks that don't send it).
    `fixed_failing_command`: a command failed and later worked in this turn (MIT-652); only
    the `commands` turn nudge reads it. `capture` is the client's capture config (MIT-945),
    already the session's variant when randomized (MIT-948).
    """

    paired: bool = True
    cost: dict[UUID, TaskCost] = field(default_factory=dict)
    fixed_failing_command: bool = False
    capture: CaptureConfig = field(default_factory=CaptureConfig)


def finish_turn(
    conn: Connection,
    session_id: str,
    model: str | None,
    used: dict[UUID, UseObservation],
    seen: TurnSeen | None = None,
) -> StopResult | None:
    """Record the model, `used`, observed outcomes (decision 0016) and recoveries (MIT-945).

    Every push the holdout drew for gets its holdout check (MIT-958); a held-out push gets
    only that, no outcome, `used` or cost (MIT-991). Only shown entries are asked about. Also
    each shown retrieval's event-rule verdict (model A, MIT-959).
    """
    turn = seen or TurnSeen()
    with conn.transaction():
        task_id = task_for_session(conn, session_id, current_reporter(conn))
        if task_id is None:
            return None
        if model:
            set_task_model(conn, task_id, model_id(conn, model))
        runs = test_runs(conn, task_id)
        retrieved = task_retrievals(conn, task_id)
        for item in retrieved:
            spent = turn.cost.get(item.retrieval_id)
            # a held-out entry was never shown, so it gets no outcome to rank it by (MIT-991)
            if item.injected:
                observed = used.get(item.retrieval_id, UseObservation(None))
                _record_observation(conn, item, runs, observed, paired=turn.paired)
                if spent is not None:
                    set_cost(conn, item.retrieval_id, spent)
            if item.holdout_rate is not None:
                tokens = None if spent is None else spent.tokens_in + spent.tokens_out
                check = holdout_check(runs, item.retrieved_at, tokens)
                save_holdout_check(conn, item.retrieval_id, check)
        shown = [item for item in retrieved if item.injected]
        nudge = _turn_nudge(conn, task_id, runs, fixed_failing_command=turn.fixed_failing_command)
        record_capture_config(conn, task_id, capture_settings(turn.capture))
        history = task_history(conn, task_id)
        _record_event_rule(conn, history, retrieved, used)
        if turn.capture.enabled:
            found, abandoned = detect_episodes(history, turn.capture)
            save_recoveries(conn, task_id, found, excluded=test_traffic())
            save_abandoned(conn, task_id, abandoned, excluded=test_traffic())
    return StopResult(
        task_id,
        # an entry only pointed at was never seen, so there is nothing to report on it
        [item.entry_id for item in shown if not item.reported and not item.pointer_only],
        fixed_failing_tests=fixed_failing_tests(runs),
        fixed_test_ids=fixed_test_ids(runs),
        searched=bool(shown),
        nudge=nudge,
    )


def capture_settings(config: CaptureConfig) -> dict[str, object]:
    """Return what the task records of its capture config (MIT-948): allow-listed fields only.

    The checklist is part of the capture prompt, so both carry that prompt's version. A hosted
    server records the versions of its own code and the detection settings the client sent.
    """
    prompt = capture_version().hash
    return capture_record(
        asdict(config)
        | {
            "trigger_type": config.trigger,
            "matching": config.steps(),
            "capture_prompt_version": prompt,
            "checklist_version": prompt,
            "matcher_version": KEY_VERSION,
            "error_signature_version": NORMALIZER_VERSION,
        }
    )


def _record_event_rule(
    conn: Connection,
    history: list[TaskEvent],
    retrieved: list[TaskRetrieval],
    used: dict[UUID, UseObservation],
) -> None:
    """Judge each entry the agent saw by the event rule (model A), when the hook looked.

    Each Stop judges again over the whole task, so a window still open now is decided later.
    """
    now = datetime.now(UTC)
    for item in retrieved:
        seen = used.get(item.retrieval_id)
        # a held-out row is the counterfactual arm: only the shown retrieval is credited
        if not item.injected or seen is None or not seen.anchors_checked or item.shown_at is None:
            continue
        verdict = judge(history, item.shown_at, seen.anchors_at, now, anchored=bool(item.anchors))
        save_event_rule(conn, item.retrieval_id, verdict)


def _turn_nudge(
    conn: Connection, task_id: UUID, runs: list[ObservedRun], *, fixed_failing_command: bool
) -> str | None:
    """Return the per-turn nudge if it is on and this turn earned it; mark the turn ended.

    It fires when the turn saw a failing test become a passing one with no search and no
    proposal in the turn (decision 0034). The `commands` setting (MIT-652, an eval condition)
    also fires when the hook saw a command fail and later work in the turn.
    """
    since = end_turn(conn, task_id)
    setting = turn_nudge_setting()
    if setting not in TURN_NUDGES:
        return None
    turn = [run for run in runs if since is None or run.at > since]
    earned = fixed_failing_tests(turn) or (setting == "commands" and fixed_failing_command)
    if not earned or acted_in_turn(conn, task_id, since):
        return None
    return TURN_NUDGES[setting][0].format(task_id=task_id)


def _record_observation(
    conn: Connection,
    item: TaskRetrieval,
    runs: list[ObservedRun],
    seen: UseObservation,
    *,
    paired: bool,
) -> None:
    after = [run for run in runs if run.at > item.retrieved_at]
    last = after[-1] if after else None
    if (
        paired
        and last is not None
        and last.exit_code == 0
        and not _follows_matched_work(last, seen)
    ):
        # The tests ended passing without the entry's work: the run says nothing about it, and
        # an earlier failure was fixed some other way, so it isn't the entry's either (0036).
        last = None
    record = merge_observation(locked_outcome(conn, item.retrieval_id), last)
    save_outcome(conn, item.retrieval_id, record)
    set_used(conn, item.retrieval_id, seen.used)
    if seen.quote_match is not None:
        set_quote_match(conn, item.retrieval_id, seen.quote_match)


def _follows_matched_work(run: ObservedRun, seen: UseObservation) -> bool:
    """Whether a passing run can be credited to the entry: it came after work that matched.

    A pass with no matched work proves nothing about the entry (decision 0036). Failing runs
    still count, so an agent's claim of success can be checked against them. `matched_at` is
    the hook's clock, so it is compared with the hook's time of the run when there is one.
    """
    if seen.used not in {"yes", "partial"}:
        return False
    ran = run.client_at or run.at  # hooks from before the run's time: the store's clock
    return seen.matched_at is None or ran > seen.matched_at


def artifact_frequencies(conn: Connection) -> ArtifactFrequencies:
    """Count fix artifacts across approved entries, for the hooks' rarity weights (0036)."""
    return count_artifacts(approved_fixes(conn))
