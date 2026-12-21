import uuid
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest
from psycopg.types.json import Jsonb

import factories
from commons.cli.main import main
from commons.domain.errors import InvalidInputError, NotFoundError
from commons.domain.reviews import ReviewDecision, ReviewRequest
from commons.service import reviews as reviews_service


def entry_state(db: psycopg.Connection, entry_id: uuid.UUID) -> tuple[Any, ...] | None:
    return db.execute(
        "SELECT status, human_reviewed FROM entries WHERE id = %s", (entry_id,)
    ).fetchone()


def reviews(db: psycopg.Connection, entry_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT decision, source, reason, reviewed_by FROM reviews WHERE entry_id = %s "
        "ORDER BY created_at",
        (entry_id,),
    ).fetchall()


@pytest.fixture
def pending_entry(db: psycopg.Connection, reporter: uuid.UUID) -> uuid.UUID:
    return factories.entry(db, reporter, status="pending")


def agent_review(
    db: psycopg.Connection, entry_id: uuid.UUID, decision: str, reason: str | None = None
) -> reviews_service.ReviewResult:
    """An agent's review, the kind an agent reviewer records (no agent MCP tool since MIT-1023)."""
    request = ReviewRequest(
        entry_id=entry_id,
        decision=cast("ReviewDecision", decision),
        reason=reason,
        source="agent",
    )
    return reviews_service.review(db, request)


def test_agent_approval_is_provisional(
    db: psycopg.Connection, reporter: uuid.UUID, pending_entry: uuid.UUID
) -> None:
    result = agent_review(db, pending_entry, "approve")
    assert (result.status, result.human_reviewed) == ("approved", False)
    assert entry_state(db, pending_entry) == ("approved", False)
    assert reviews(db, pending_entry) == [("approve", "agent", None, reporter)]


def test_agent_reject_needs_a_reason(db: psycopg.Connection, pending_entry: uuid.UUID) -> None:
    with pytest.raises(InvalidInputError):
        agent_review(db, pending_entry, "reject", " ")
    assert entry_state(db, pending_entry) == ("pending", False)

    assert agent_review(db, pending_entry, "reject", "Wrong cause.").status == "rejected"


def test_multiple_reviewers_are_all_kept(db: psycopg.Connection, pending_entry: uuid.UUID) -> None:
    agent_review(db, pending_entry, "approve")
    agent_review(db, pending_entry, "reject", "Outdated.")
    assert [row[:2] for row in reviews(db, pending_entry)] == [
        ("approve", "agent"),
        ("reject", "agent"),
    ]
    assert entry_state(db, pending_entry) == ("rejected", False)


def test_unknown_and_retired_entries(db: psycopg.Connection, reporter: uuid.UUID) -> None:
    with pytest.raises(NotFoundError):
        agent_review(db, uuid.uuid4(), "approve")

    retired = factories.entry(db, reporter, status="retired")
    with pytest.raises(InvalidInputError):
        agent_review(db, retired, "approve")
    assert reviews(db, retired) == []


def test_pending_lists_entries_without_a_human_review(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    waiting = factories.entry(
        db, reporter, status="pending", symptom="first", created_at="2026-01-01"
    )
    agent_approved = factories.entry(db, reporter, symptom="second", created_at="2026-01-02")
    reviewed = factories.entry(db, reporter, human_reviewed=True)
    retired = factories.entry(db, reporter, status="retired")
    agent_review(db, agent_approved, "approve")

    # Other test files commit entries to the shared database; look only at ours.
    ours = {waiting, agent_approved, reviewed, retired}
    mine = [e for e in reviews_service.pending(db) if e.entry_id in ours]
    assert [(e.entry_id, e.status, e.agent_reviews) for e in mine] == [
        (waiting, "pending", 0),
        (agent_approved, "approved", 1),
    ]
    assert mine[0].symptom == "first"
    assert mine[0].proposed_by_model == "claude-opus-5-5"


class TestHumanReviewCli:
    """`commons review` commits, so these tests use their own committed entry."""

    @pytest.fixture
    def committed_entry(
        self, database_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> uuid.UUID:
        monkeypatch.setenv("COMMONS_DATABASE_URL", database_url)
        monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))
        pseudonym = f"human-{uuid.uuid4().hex[:8]}"
        assert main(["init", "--pseudonym", pseudonym]) == 0
        with psycopg.connect(database_url) as conn:
            (reporter,) = conn.execute(
                "SELECT id FROM reporters WHERE pseudonym = %s", (pseudonym,)
            ).fetchone() or (None,)
            assert isinstance(reporter, uuid.UUID)
            return factories.entry(conn, reporter, status="pending")

    def test_human_review_overrides_agent_review(
        self,
        database_url: str,
        committed_entry: uuid.UUID,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        with psycopg.connect(database_url) as conn:
            conn.execute(
                "INSERT INTO reviews (entry_id, reviewed_by, decision, source) "
                "SELECT id, created_by, 'approve', 'agent' FROM entries WHERE id = %s",
                (committed_entry,),
            )
        assert main(["review", str(committed_entry), "reject", "--reason", "Wrong fix."]) == 0
        assert capsys.readouterr().out == f"entry {committed_entry}: rejected (human reviewed)\n"
        with psycopg.connect(database_url) as conn:
            assert entry_state(conn, committed_entry) == ("rejected", True)
            assert [row[:3] for row in reviews(conn, committed_entry)] == [
                ("approve", "agent", None),
                ("reject", "human", "Wrong fix."),
            ]

    def test_pending_cli_shows_the_entry(
        self, committed_entry: uuid.UUID, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(["pending"]) == 0
        assert f"{committed_entry}  pending" in (out := capsys.readouterr().out)
        assert "0 agent review(s)" in out.split(str(committed_entry))[1].splitlines()[0]

    def test_pending_cli_shows_what_a_correction_says_the_docs_say(
        self, committed_entry: uuid.UUID, database_url: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        claim = "The markupsafe docs say soft_unicode is still exported."
        with psycopg.connect(database_url) as conn:
            conn.execute("UPDATE entries SET docs_say = %s WHERE id = %s", (claim, committed_entry))
        assert main(["pending"]) == 0
        assert f"docs say: {claim} (correction)" in capsys.readouterr().out

    def test_pending_cli_shows_the_observed_signature(
        self, committed_entry: uuid.UUID, database_url: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        observed = {"error_type": "TypeError", "message_template": ""}  # outside full_trace
        with psycopg.connect(database_url) as conn:
            conn.execute(
                "UPDATE entries SET observed_signature = %s WHERE id = %s",
                (Jsonb(observed), committed_entry),
            )
        assert main(["pending"]) == 0
        assert "pushed on: TypeError (observed at capture)" in capsys.readouterr().out

    def test_cli_errors_exit_1(
        self, committed_entry: uuid.UUID, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(["review", str(committed_entry), "reject"]) == 1
        assert main(["review", str(uuid.uuid4()), "approve"]) == 1
        err = capsys.readouterr().err
        assert "reason is required" in err
        assert "No entry" in err
