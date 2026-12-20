from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from commons.domain.outcomes import VerdictResult
from commons.store.connection import Connection


@dataclass(frozen=True)
class JudgedRetrieval:
    """A retrieval with what the judge's prompt and its family check need (model G)."""

    entry_id: UUID
    symptom: str
    cause: str
    fix: str
    author: str  # pseudonym, hidden from the judge
    author_model: str
    task_id: UUID | None
    session_id: str | None
    retrieved_at: datetime


def judged_retrieval(conn: Connection, retrieval_id: UUID) -> JudgedRetrieval | None:
    """Return the retrieval's entry, its author and model, and the task's session."""
    with conn.cursor(row_factory=class_row(JudgedRetrieval)) as cursor:
        cursor.execute(
            "SELECT e.id AS entry_id, e.symptom, e.cause, e.fix, a.pseudonym AS author, "
            "m.name AS author_model, r.task_id, t.session_id, r.created_at AS retrieved_at "
            "FROM counted_retrievals r JOIN entries e ON e.id = r.entry_id "
            "JOIN reporters a ON a.id = e.created_by "
            "JOIN models m ON m.id = e.created_by_model "
            "LEFT JOIN tasks t ON t.id = r.task_id WHERE r.id = %s",
            (retrieval_id,),
        )
        return cursor.fetchone()


def save_judge_verdict(
    conn: Connection,
    retrieval_id: UUID,
    model_version: str,
    result: VerdictResult,
    *,
    check_passed: bool | None,
    evidence: dict[str, object],
) -> None:
    """Write or replace the judge's verdict; an LLM judge is never credited (model G)."""
    conn.execute(
        "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version, "
        "result, check_passed, used_for_credit, evidence) "
        "VALUES (%s, 'llm_judge', %s, %s, %s, false, %s) "
        "ON CONFLICT (retrieval_id, attribution_model, model_version) DO UPDATE SET "
        "result = EXCLUDED.result, check_passed = EXCLUDED.check_passed, "
        "evidence = EXCLUDED.evidence",
        (retrieval_id, model_version, result, check_passed, Jsonb(evidence)),
    )
