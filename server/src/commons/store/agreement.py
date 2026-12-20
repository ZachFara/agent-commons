"""The verdicts the attribution comparison report sets against replay and the holdout (MIT-963)."""

from dataclasses import dataclass
from uuid import UUID

from psycopg.rows import class_row

from commons.domain.outcomes import VerdictResult
from commons.store.connection import Connection


@dataclass(frozen=True)
class ComparedVerdict:
    """One decided verdict of a compared model on a shown retrieval.

    `verdict_model` is the model that gave it: the judge for an LLM judge, else the agent's.
    `replay` is the retrieval's decided replay verdict, if it has one.
    """

    attribution_model: str
    entry_id: UUID
    result: VerdictResult
    verdict_model: str
    author_model: str
    replay: VerdictResult | None


# Held-out retrievals are left out: the agent never saw the entry, so no verdict there judges it.
_VERDICTS = """
SELECT v.attribution_model::text, r.entry_id, v.result::text,
    CASE WHEN v.attribution_model = 'llm_judge' THEN v.evidence->>'judge_model'
        ELSE m.name END AS verdict_model,
    a.name AS author_model,
    (SELECT p.result::text FROM counted_attribution_verdicts p
        WHERE p.retrieval_id = v.retrieval_id AND p.attribution_model = 'replay'
        AND p.result <> 'unknown' ORDER BY p.updated_at DESC LIMIT 1) AS replay
FROM counted_attribution_verdicts v
JOIN counted_retrievals r ON r.id = v.retrieval_id
JOIN models m ON m.id = r.model_id
JOIN entries e ON e.id = r.entry_id AND e.deleted_at IS NULL
JOIN models a ON a.id = e.created_by_model
WHERE r.injected AND v.result <> 'unknown'
    AND v.attribution_model NOT IN ('holdout', 'replay')
"""


def compared_verdicts(conn: Connection) -> list[ComparedVerdict]:
    """Return every decided verdict of the models the report compares."""
    with conn.cursor(row_factory=class_row(ComparedVerdict)) as cursor:
        cursor.execute(_VERDICTS)
        return cursor.fetchall()
