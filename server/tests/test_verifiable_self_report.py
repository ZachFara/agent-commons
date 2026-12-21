"""Attribution model E, the verifiable self-report (MIT-962): a quoted change, checked."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

import factories
from commons.domain.errors import InvalidInputError
from commons.domain.observations import ToolUse
from commons.domain.outcomes import Applied, OutcomeKind, Report, validate_report
from commons.domain.search import SearchRequest
from commons.domain.usage import Evidence, quote_match
from commons.mcp.server import build_server
from commons.service import hook_client, reports
from commons.service import search as search_service
from commons.service.agent_text import VARIANTS, hook_version
from commons.service.hook_client import RemoteBackend
from commons.service.identity import acting_as
from commons.service.keys import create_key
from commons.store.connection import Connection
from commons.store.reporters import find_reporter
from commons.web.app import build_app
from hook_env import HookEnv
from mcp_client import call
from test_hook_stop import Session

FIX = "Pin `markupsafe<2.1` and run `pip check`."
HOOK_VERSION = hook_version(VARIANTS["baseline"])


def test_a_quote_matches_whole_lines_ignoring_whitespace() -> None:
    edits = [Evidence("deps = [\n    'markupsafe<2.1',\n]", path="/r/pyproject.toml")]
    assert quote_match("'markupsafe<2.1',", edits) == 1
    assert quote_match("  'markupsafe<2.1',  \n  pip   check", [*edits, Evidence("pip check")]) == 1


def test_a_partly_found_quote_is_a_share() -> None:
    edits = [Evidence("markupsafe<2.1", path="/r/requirements.txt")]
    assert quote_match("markupsafe<2.1\njinja2==3.0.3", edits) == 0.5
    assert quote_match("jinja2==3.0.3", edits) == 0


def test_prose_edits_do_not_verify_a_quote() -> None:
    """Decision 0036: writing the line into notes is not applying it."""
    notes = [Evidence("markupsafe<2.1", path="/r/NOTES.md")]
    assert quote_match("markupsafe<2.1", notes) == 0


def test_a_quote_with_nothing_checkable_is_unverifiable() -> None:
    assert quote_match("}\n  \n)", [Evidence("}")]) is None


def test_an_empty_quote_is_refused() -> None:
    applied = Applied(uuid.uuid4(), "   ")
    request = Report(uuid.uuid4(), uuid.uuid4(), "Helped.", None, None, applied)
    with pytest.raises(InvalidInputError, match="quoted_change"):
        validate_report(request)


@pytest.fixture
def app(db: psycopg.Connection) -> Starlette:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return build_app(test_connection, hosted=True)


class Hosted:
    """One hosted session that retrieved an entry; the hook client runs on this machine."""

    def __init__(self, app: Starlette, db: psycopg.Connection) -> None:
        self.db = db
        name = f"e-{uuid.uuid4().hex[:8]}"
        key = create_key(db, name, admin=False)
        self.backend = RemoteBackend(TestClient(app, headers={"authorization": f"Bearer {key}"}))
        self.session = str(uuid.uuid4())
        self.task_id = hook_client.on_session_start(self.backend, self.session, None, HOOK_VERSION)
        reporter = find_reporter(db, name)
        assert reporter is not None
        self.reporter = reporter
        word = f"echeck{uuid.uuid4().hex[:8]}"
        self.entry_id = factories.entry(db, reporter, symptom=word, fix=FIX)
        with acting_as(reporter):
            search_service.search(db, SearchRequest(word, self.task_id, None, 5), "claude-x")

    def edit(self, path: str, text: str) -> None:
        hook_client.on_tool_use(self.backend, ToolUse(self.session, "Edit", None, path, text, None))

    def bash(self, command: str, exit_code: int) -> None:
        hook_client.on_tool_use(
            self.backend, ToolUse(self.session, "Bash", command, None, None, exit_code)
        )

    def stop(self) -> None:
        hook_client.on_stop(self.backend, self.session, None)

    def report(
        self, quote: str, *, entry_id: uuid.UUID | None = None, outcome: OutcomeKind | None = None
    ) -> None:
        applied = Applied(entry_id or self.entry_id, quote)
        request = Report(self.task_id, self.entry_id, "Applied it.", outcome, None, applied)
        with acting_as(self.reporter):
            reports.report(self.db, request, None)

    def verdict(self) -> tuple[Any, ...] | None:
        return self.db.execute(
            "SELECT v.result::text, v.check_passed, v.used_for_credit, v.evidence, "
            "v.model_version FROM attribution_verdicts v JOIN retrievals r "
            "ON r.id = v.retrieval_id WHERE r.task_id = %s "
            "AND v.attribution_model = 'verifiable_self_report'",
            (self.task_id,),
        ).fetchone()


@pytest.fixture
def hosted(
    app: Starlette, db: psycopg.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Hosted:
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    return Hosted(app, db)


def test_a_verified_quote_and_an_observed_pass_is_helpful_but_never_credited(
    hosted: Hosted,
) -> None:
    hosted.edit("/p/requirements.txt", "markupsafe<2.1\n")
    hosted.bash("pytest -q", 0)
    hosted.report("markupsafe<2.1", outcome="tests_passed")
    assert hosted.verdict() == (
        "unknown",
        None,
        False,
        {"verified": False, "same_entry": True},
        "quote-v1",
    )  # reported, not yet checked: the Stop hook checks the quote

    hosted.stop()
    assert hosted.verdict() == (
        "helpful",
        True,
        False,
        {"verified": True, "same_entry": True, "quote_match": 1},
        "quote-v1",
    )


def test_a_verified_quote_with_an_observed_failure_is_harmful(hosted: Hosted) -> None:
    hosted.edit("/p/requirements.txt", "markupsafe<2.1")
    hosted.bash("pytest -q", 1)
    hosted.report("markupsafe<2.1")
    hosted.stop()
    verdict = hosted.verdict()
    assert verdict is not None
    assert verdict[:2] == ("harmful", False)


def test_a_partly_found_quote_stays_unknown(hosted: Hosted) -> None:
    hosted.edit("/p/requirements.txt", "markupsafe<2.1")
    hosted.bash("pytest -q", 0)
    hosted.report("markupsafe<2.1\njinja2==3.0.3")
    hosted.stop()
    verdict = hosted.verdict()
    assert verdict is not None
    assert (verdict[0], verdict[3]["verified"], verdict[3]["quote_match"]) == (
        "unknown",
        False,
        0.5,
    )


def test_a_quote_written_only_into_notes_is_not_verified(hosted: Hosted) -> None:
    hosted.edit("/p/docs/fix.md", "markupsafe<2.1")
    hosted.bash("pytest -q", 0)
    hosted.report("markupsafe<2.1")
    hosted.stop()
    verdict = hosted.verdict()
    assert verdict is not None
    assert (verdict[0], verdict[3]["quote_match"]) == ("unknown", 0)


def test_naming_another_entry_is_not_verified(hosted: Hosted) -> None:
    hosted.edit("/p/requirements.txt", "markupsafe<2.1")
    hosted.bash("pytest -q", 0)
    hosted.report("markupsafe<2.1", entry_id=uuid.uuid4())
    hosted.stop()
    verdict = hosted.verdict()
    assert verdict is not None
    assert (verdict[0], verdict[3]["same_entry"], verdict[3]["verified"]) == (
        "unknown",
        False,
        False,
    )


def test_the_agents_own_outcome_is_not_a_check(hosted: Hosted) -> None:
    """No hook saw a test run: the claim is verified, but only the agent says it passed."""
    hosted.edit("/p/requirements.txt", "markupsafe<2.1")
    hosted.report("markupsafe<2.1", outcome="tests_passed")
    hosted.stop()
    verdict = hosted.verdict()
    assert verdict is not None
    assert verdict[:2] == ("unknown", None)
    assert verdict[3]["verified"] is True


def test_a_report_without_a_claim_writes_no_verdict(hosted: Hosted) -> None:
    request = Report(hosted.task_id, hosted.entry_id, "Helped.", "tests_passed", None)
    with acting_as(hosted.reporter):
        reports.report(hosted.db, request, None)
    hosted.stop()
    assert hosted.verdict() is None


def test_the_claim_is_scrubbed_before_it_is_stored(hosted: Hosted) -> None:
    hosted.report("export OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz0123456789")
    stored = hosted.db.execute(
        "SELECT o.evidence->'applied'->>'quoted_change' FROM outcomes o "
        "JOIN retrievals r ON r.id = o.retrieval_id WHERE r.task_id = %s",
        (hosted.task_id,),
    ).fetchone()
    assert stored is not None
    assert "sk-abcdefghij" not in stored[0]


def test_quote_match_must_be_a_share(app: Starlette, db: psycopg.Connection) -> None:
    key = create_key(db, f"e-{uuid.uuid4().hex[:8]}", admin=False)
    http = TestClient(app, headers={"authorization": f"Bearer {key}"})
    http.post("/api/hooks/session-start", json={"session_id": "s"})
    body = {"session_id": "s", "used": {}, "quote_match": {str(uuid.uuid4()): 2}}
    response = http.post("/api/hooks/stop", json=body)
    assert response.status_code == 400
    assert "quote_match" in response.json()["error"]["message"]


def test_the_mcp_report_tool_takes_a_claim_and_the_local_stop_hook_checks_it(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = HookEnv(database_url, tmp_path, monkeypatch)
    env.init()
    session = Session(env, database_url, tmp_path)
    session.search()
    session.tool("Edit", {"file_path": "/r/requirements.txt", "new_string": "markupsafe<2.1"})
    session.tool("Bash", {"command": "pytest -q"})
    arguments = {
        "task_id": session.task_id,
        "entry_id": str(session.entry_id),
        "agent_assessment": "Pinned it.",
        "applied": {"entry_id": str(session.entry_id), "quoted_change": "markupsafe<2.1"},
    }
    assert "error" not in call(build_server(capture=True), "report", arguments)
    session.stop()
    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            "SELECT v.result::text, v.used_for_credit FROM attribution_verdicts v "
            "JOIN retrievals r ON r.id = v.retrieval_id WHERE r.task_id = %s "
            "AND v.attribution_model = 'verifiable_self_report'",
            (session.task_id,),
        ).fetchone()
    assert row == ("helpful", False)
