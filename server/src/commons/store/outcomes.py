from uuid import UUID

from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from commons.domain.event_rule import EVENT_RULE_VERSION, EventVerdict
from commons.domain.holdout import HOLDOUT_VERSION, HoldoutCheck
from commons.domain.models import UNKNOWN_MODEL
from commons.domain.observations import TaskCost
from commons.domain.outcomes import OutcomeRecord, Usage
from commons.domain.survival import SURVIVAL_VERSION, SurvivalVerdict
from commons.store.connection import Connection
from commons.store.rows import returned_id


def task_retrieval(
    conn: Connection, task_id: UUID, entry_id: UUID, reporter_id: UUID
) -> UUID | None:
    """Return this reporter's earliest retrieval of the entry in the task that showed it.

    Outcomes attach to the earliest one, so a task counts once however often it searched. A
    held-out push never showed the entry, so a report is never about it (MIT-958).
    """
    row = conn.execute(
        "SELECT id FROM retrievals WHERE task_id = %s AND entry_id = %s AND reporter_id = %s "
        "AND injected "
        "ORDER BY created_at, rank_position LIMIT 1",
        (task_id, entry_id, reporter_id),
    ).fetchone()
    return None if row is None else returned_id(row)


def locked_outcome(conn: Connection, retrieval_id: UUID) -> OutcomeRecord | None:
    """Return the retrieval's outcome, locked for update, or None if there is none yet."""
    with conn.cursor(row_factory=class_row(OutcomeRecord)) as cursor:
        cursor.execute(
            "SELECT outcome, evidence, agent_assessment FROM outcomes "
            "WHERE retrieval_id = %s FOR UPDATE",
            (retrieval_id,),
        )
        return cursor.fetchone()


def save_outcome(
    conn: Connection, retrieval_id: UUID, record: OutcomeRecord, reported_by: UUID | None = None
) -> UUID:
    """Insert or replace the outcome fields for a retrieval and return the outcome id.

    `reported_by` is the reporting model's row. A known model replaces the stored one; hooks
    (none) and reports without a model (`unknown`) keep it, so unknown only fills a gap.
    """
    cursor = conn.execute(
        "INSERT INTO outcomes (retrieval_id, outcome, evidence, agent_assessment, "
        "reported_by_model) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (retrieval_id) DO UPDATE SET "
        # A standing correction of the outcome (decision 0030) wins over later reports.
        "outcome = CASE WHEN EXISTS (SELECT 1 FROM corrections c "
        "  WHERE c.target_table = 'outcomes' AND c.target_id = outcomes.id "
        "  AND c.field = 'outcome' AND c.undone_at IS NULL) "
        "THEN outcomes.outcome ELSE EXCLUDED.outcome END, evidence = EXCLUDED.evidence, "
        "agent_assessment = EXCLUDED.agent_assessment, "
        "reported_by_model = COALESCE(NULLIF(EXCLUDED.reported_by_model, (SELECT id FROM models "
        "  WHERE provider = '' AND name = %s AND version = '')), "
        "outcomes.reported_by_model, EXCLUDED.reported_by_model) RETURNING id",
        (
            retrieval_id,
            record.outcome,
            Jsonb(record.evidence),
            record.agent_assessment,
            reported_by,
            UNKNOWN_MODEL,
        ),
    )
    return returned_id(cursor.fetchone())


def set_cost(conn: Connection, retrieval_id: UUID, cost: TaskCost) -> None:
    """Record what the task cost after the retrieval (observed by hooks).

    Each Stop recomputes the whole cost, so this overwrites. Corrections (decision 0030) cover
    only `used`, `outcome` and `excluded`, so there is no corrected cost to keep.
    """
    conn.execute(
        "UPDATE outcomes SET tokens_in = %s, tokens_out = %s, wall_clock_seconds = %s "
        "WHERE retrieval_id = %s",
        (cost.tokens_in, cost.tokens_out, cost.wall_clock_seconds, retrieval_id),
    )


def set_used(conn: Connection, retrieval_id: UUID, used: Usage | None) -> None:
    """Record whether the entry's fix was used (observed by hooks; NULL = unknown).

    A corrected `used` stands: later Stop hooks don't overwrite it.
    """
    conn.execute(
        "UPDATE outcomes SET used = %s WHERE retrieval_id = %s AND NOT EXISTS ("
        "  SELECT 1 FROM corrections c WHERE c.target_table = 'outcomes' "
        "  AND c.target_id = outcomes.id AND c.field = 'used' AND c.undone_at IS NULL)",
        (used, retrieval_id),
    )


def save_survival(conn: Connection, retrieval_id: UUID, verdict: SurvivalVerdict) -> None:
    """Write the retrieval's survival verdict (model H): credited, it can turn a credit (0063)."""
    conn.execute(
        "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version, "
        "result, survived_days, used_for_credit, evidence) "
        "VALUES (%s, 'survival', %s, %s, %s, true, %s) "
        "ON CONFLICT (retrieval_id, attribution_model, model_version) DO UPDATE SET "
        "result = EXCLUDED.result, survived_days = EXCLUDED.survived_days, "
        "evidence = EXCLUDED.evidence",
        (
            retrieval_id,
            SURVIVAL_VERSION,
            verdict.result(),
            verdict.survived_days,
            Jsonb({"landed": verdict.landed, "reverted": verdict.reverted}),
        ),
    )


def save_event_rule(conn: Connection, retrieval_id: UUID, verdict: EventVerdict) -> None:
    """Write the retrieval's event-rule verdict (model A), credited beside the diff check."""
    conn.execute(
        "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version, "
        "result, anchors_touched, check_passed, attempts_after, used_for_credit, evidence) "
        "VALUES (%s, 'event_rule', %s, %s, %s, %s, %s, true, %s) "
        "ON CONFLICT (retrieval_id, attribution_model, model_version) DO UPDATE SET "
        "result = EXCLUDED.result, anchors_touched = EXCLUDED.anchors_touched, "
        "check_passed = EXCLUDED.check_passed, attempts_after = EXCLUDED.attempts_after, "
        "evidence = EXCLUDED.evidence",
        (
            retrieval_id,
            EVENT_RULE_VERSION,
            verdict.result,
            verdict.anchors_touched,
            verdict.check_passed,
            verdict.attempts_after,
            Jsonb({"reason": verdict.reason}),
        ),
    )


def save_holdout_check(conn: Connection, retrieval_id: UUID, check: HoldoutCheck) -> None:
    """Write what followed a push, shown or held out (model C): never credited per retrieval.

    A Stop that sent no cost keeps the tokens an earlier one recorded.
    """
    conn.execute(
        "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version, "
        "check_passed, attempts_after, tokens_after, used_for_credit) "
        "VALUES (%s, 'holdout', %s, %s, %s, %s, false) "
        "ON CONFLICT (retrieval_id, attribution_model, model_version) DO UPDATE SET "
        "check_passed = EXCLUDED.check_passed, attempts_after = EXCLUDED.attempts_after, "
        "tokens_after = coalesce(EXCLUDED.tokens_after, attribution_verdicts.tokens_after)",
        (
            retrieval_id,
            HOLDOUT_VERSION,
            check.check_passed,
            check.attempts_after,
            check.tokens_after,
        ),
    )


def set_quote_match(conn: Connection, retrieval_id: UUID, share: float) -> None:
    """Record how much of the agent's quoted change the hooks saw it make (model E)."""
    conn.execute(
        "UPDATE outcomes SET evidence = jsonb_set(evidence, '{applied,matched}', to_jsonb(%s)) "
        "WHERE retrieval_id = %s AND evidence->'applied' IS NOT NULL",
        (share, retrieval_id),
    )
