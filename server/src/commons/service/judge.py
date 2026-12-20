"""Attribution model G, the LLM judge: off unless someone runs `commons judge`.

`commons judge prompt` renders the prompt for one retrieval from this machine's spool and the
task's test runs; any model is given it; `commons judge record` stores its answers as a verdict
that is never credited (decision 2026-12-20-MIT-962-self-report-and-judge). Running the
model is left to the operator, so the choice of provider and what leaves the machine stays
theirs.
"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from commons.domain.errors import NotFoundError
from commons.domain.judge import (
    JudgedEntry,
    judge_prompt_version,
    judge_result,
    model_family,
    parse_answers,
    render_judge_prompt,
)
from commons.domain.outcomes import VerdictResult
from commons.domain.usage import is_prose
from commons.service.hook_client import CLOCK_SKEW
from commons.service.local_state import read_spool
from commons.store.connection import Connection
from commons.store.judgements import JudgedRetrieval, judged_retrieval, save_judge_verdict
from commons.store.prompt_versions import prompt_version_id
from commons.store.task_events import test_runs


def judge_prompt(conn: Connection, retrieval_id: UUID) -> str:
    """Render the judge's prompt for the retrieval, its entry anonymized."""
    found = _retrieval(conn, retrieval_id)
    entry = JudgedEntry(found.symptom, found.cause, found.fix)
    hide = (str(found.entry_id), found.author, found.author_model)
    return render_judge_prompt(entry, _excerpt(conn, found), hide)


@dataclass(frozen=True)
class Judgement:
    """The stored verdict, and whether the judge shares the author's model family."""

    result: VerdictResult
    same_family: bool


def record_judgement(
    conn: Connection, retrieval_id: UUID, judge_model: str, answer: str
) -> Judgement:
    """Store the judge's yes/no answers as an `llm_judge` verdict, never credited."""
    found = _retrieval(conn, retrieval_id)
    answers = parse_answers(answer)
    result = judge_result(answers)
    version = judge_prompt_version()
    same_family = model_family(judge_model) == model_family(found.author_model)
    evidence: dict[str, object] = {
        "answers": answers,
        "judge_model": judge_model,
        "same_family": same_family,
        "prompt_hash": version.hash,
    }
    with conn.transaction():
        prompt_version_id(conn, version)
        save_judge_verdict(
            conn,
            retrieval_id,
            f"{version.hash[:12]}/{judge_model}",
            result,
            check_passed=answers.get("check_passed"),
            evidence=evidence,
        )
    return Judgement(result, same_family)


def _retrieval(conn: Connection, retrieval_id: UUID) -> JudgedRetrieval:
    found = judged_retrieval(conn, retrieval_id)
    if found is None:
        msg = f"No retrieval {retrieval_id}."
        raise NotFoundError(msg)
    return found


def _excerpt(conn: Connection, found: JudgedRetrieval) -> list[str]:
    """Commands, code edits and test results after the retrieval, oldest first.

    Edits come from this machine's spool, so only the machine that ran the session has
    them. Prose edits are left out, as for `used` (decision 0036).
    """
    since = found.retrieved_at - CLOCK_SKEW
    timed: list[tuple[datetime, str]] = []
    for record in read_spool(found.session_id) if found.session_id else []:
        at = record.get("at")
        when = datetime.fromisoformat(at) if isinstance(at, str) else found.retrieved_at
        path = record.get("path")
        if when < since or (isinstance(path, str) and is_prose(path)):
            continue
        for key, mark in (("command", "$"), ("text", f"+ {path}:"), ("removed", f"- {path}:")):
            if record.get(key):
                timed.append((when, f"{mark} {record[key]}"))
    runs = test_runs(conn, found.task_id) if found.task_id else []
    timed += [
        (run.client_at or run.at, f"test run `{run.command}` exited {run.exit_code}")
        for run in runs
        if run.at > found.retrieved_at
    ]
    return [line for _, line in sorted(timed, key=lambda pair: pair[0])]
