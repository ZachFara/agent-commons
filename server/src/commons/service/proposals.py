from dataclasses import dataclass
from uuid import UUID

from commons.domain.entries import EntryStatus, Proposal, validate_proposal
from commons.domain.prompts import PromptVersion
from commons.privacy.redaction import redact_proposal
from commons.privacy.risks import scan_proposal
from commons.service.anchors import store_derived
from commons.service.duplicates import flag_duplicates
from commons.service.environments import for_sharing
from commons.service.identity import current_agent, current_model, current_reporter
from commons.service.rates import limit
from commons.service.trust import after_propose
from commons.store.connection import Connection
from commons.store.entries import insert_entry, set_author_agent, set_risk_report
from commons.store.prompt_versions import prompt_version_id


@dataclass(frozen=True)
class ProposeResult:
    """The new entry and what was redacted from it before writing."""

    entry_id: UUID
    status: EntryStatus
    redaction_report: dict[str, object]


def propose(
    conn: Connection,
    proposal: Proposal,
    model: str | None,
    *,
    prompt: PromptVersion | None = None,
) -> ProposeResult:
    """Validate, redact, and store a pending entry from this machine's reporter.

    Validation runs before redaction so its messages describe what the agent sent. `prompt`
    is the text the MCP server served; the entry points at it (decision MIT-566).
    """
    validate_proposal(proposal)
    with conn.transaction():
        # Generalized before redaction, so the report covers only what is stored (MIT-970).
        redacted, redaction_report = redact_proposal(for_sharing(conn, proposal))
        redacted, risk_report = scan_proposal(redacted)
        limit(conn, "propose")
        reporter = current_reporter(conn)
        model_row = current_model(conn, model)
        entry_id = insert_entry(
            conn,
            redacted,
            redaction_report,
            created_by=reporter,
            created_by_model=model_row,
            prompt_version_id=prompt_version_id(conn, prompt),
        )
        set_author_agent(conn, entry_id, current_agent().as_json())
        set_risk_report(conn, entry_id, risk_report)
        store_derived(conn, entry_id, redacted.symptom, redacted.fix, redacted.environment)
        # Flagged for the reviewer only: the reply to the agent is unchanged (decision 0027).
        candidates = flag_duplicates(conn, entry_id, redacted, reporter)
        risky = bool(risk_report.get("findings"))
        approved = after_propose(conn, entry_id, reporter, risky=risky, duplicate=bool(candidates))
    status: EntryStatus = "approved" if approved else "pending"
    return ProposeResult(entry_id=entry_id, status=status, redaction_report=redaction_report)
