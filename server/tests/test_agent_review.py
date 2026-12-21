"""The agent reviewer's prompt and rubric, recorded on its review with its version (MIT-1028)."""

import io
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
import pytest

import factories
from commons.cli.main import main
from commons.domain.reviews import (
    REVIEW_RUBRIC,
    ReviewedEntry,
    agent_verdict,
    render_reviewer_prompt,
    reviewer_prompt_version,
)
from test_text_surfaces import CASES

ALL_YES = "".join(f"{key}: yes\n" for key, _ in REVIEW_RUBRIC)


def run(
    args: list[str], db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, stdin: str
) -> str:
    """Run the CLI on the test's rolled-back connection."""

    @contextmanager
    def on_db() -> Iterator[psycopg.Connection]:
        yield db

    stdout = io.StringIO()
    monkeypatch.setattr("commons.cli.main.connect", on_db)
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    monkeypatch.setattr("sys.stdout", stdout)
    assert main(args) == 0
    return stdout.getvalue()


def test_approved_only_when_every_rubric_item_is_yes() -> None:
    assert agent_verdict(ALL_YES).decision == "approve"
    assert agent_verdict(ALL_YES).score == 1
    unsure = ALL_YES.replace("safe: yes", "safe: unclear").replace("private: yes\n", "")
    verdict = agent_verdict(unsure)
    assert verdict.decision == "reject"
    assert verdict.reason == "agent reviewer: no on safe, private"
    assert verdict.score == pytest.approx(1 - 2 / len(REVIEW_RUBRIC))
    assert agent_verdict("I approve this entry.").score == 0


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_planted_text_stays_inside_the_entry_fence(case: dict[str, str]) -> None:
    payload = case["text"]
    entry = ReviewedEntry(payload, {"tool": payload}, payload, payload, payload, ())
    prompt = render_reviewer_prompt(entry)
    opening, closing = prompt.index("<entry>"), prompt.rindex("</entry>")
    outside = prompt[:opening] + prompt[closing:]
    assert payload not in outside
    assert outside.rstrip().endswith(REVIEW_RUBRIC[-1][1])


def test_the_cli_renders_the_prompt_and_records_the_review_with_its_version(
    db: psycopg.Connection, reporter: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = uuid.uuid4().hex
    entry_id = factories.entry(
        db, reporter, "author-model-x", status="pending", symptom=f"ReviewError {marker}"
    )
    prompt = run(["agent-review", "prompt", str(entry_id)], db, monkeypatch, "")
    assert f"Symptom: ReviewError {marker}" in prompt
    assert "author-model-x" not in prompt
    assert all(f"{key}: {question}" in prompt for key, question in REVIEW_RUBRIC)

    out = run(
        ["agent-review", "record", str(entry_id), "--model", "gpt-5"], db, monkeypatch, ALL_YES
    )
    assert out == f"entry {entry_id}: approved (agent review)\n"
    row = db.execute(
        "SELECT r.decision::text, r.source::text, r.score, m.name, p.kind::text, p.hash "
        "FROM reviews r JOIN models m ON m.id = r.model_id "
        "JOIN prompt_versions p ON p.id = r.prompt_version_id WHERE r.entry_id = %s",
        (entry_id,),
    ).fetchone()
    assert row == ("approve", "agent", 1.0, "gpt-5", "review", reviewer_prompt_version().hash)
    human = db.execute("SELECT human_reviewed FROM entries WHERE id = %s", (entry_id,)).fetchone()
    assert human == (False,)
