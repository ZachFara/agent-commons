"""When each querying path fires, what it costs, whether it helps (MIT-955)."""

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import psycopg
import pytest
from starlette.testclient import TestClient
from tools.replay_injections import moments, replay, report

import factories
from commons.cli.main import main
from commons.domain.injection import InjectionConfig, PathConfig
from commons.store import insights
from commons.store.connection import Connection
from commons.web import app as web


def word() -> str:
    return f"replaycheck{uuid.uuid4().hex[:8]}"


def call(call_id: str, name: str, **arguments: str) -> dict[str, Any]:
    content = [{"type": "tool_use", "id": call_id, "name": name, "input": arguments}]
    return {"type": "assistant", "message": {"role": "assistant", "content": content}}


def result(call_id: str, output: str, *, error: bool) -> dict[str, Any]:
    block = {"type": "tool_result", "tool_use_id": call_id, "content": output, "is_error": error}
    return {"type": "user", "message": {"role": "user", "content": [block]}}


def prompt(text: str) -> dict[str, Any]:
    return {"type": "user", "message": {"role": "user", "content": text}}


def write_jsonl(path: Path, records: list[dict[str, Any]]) -> Path:
    path.write_text("\n".join(map(json.dumps, records)) + "\nnot json\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- replay


def test_a_transcript_gives_one_cue_per_moment(tmp_path: Path) -> None:
    transcript = write_jsonl(
        tmp_path / "session.jsonl",
        [
            prompt("fix the build"),
            call("a", "Bash", command="pip install leftpad"),
            result("a", "Successfully installed", error=False),
            call("b", "Bash", command="make"),
            result("b", "make: *** [all] Error 2", error=True),
            call("c", "Bash", command="pytest -q | tail -3"),
            result("c", "1 failed, 2 passed in 0.12s", error=False),
            call("d", "Edit", file_path="src/app.py", old_string="a", new_string="b"),
            call("e", "Bash", command="ls"),
            result("e", "README.md", error=False),
            {"type": "user", "isMeta": True, "message": {"content": "<command-name>"}},
            {
                "type": "user",
                "isMeta": True,
                "message": {"content": [{"type": "text", "text": "Base directory for this skill"}]},
            },
            {"type": "user", "isCompactSummary": True, "message": {"content": "This session is"}},
            prompt("<local-command-stdout>Set model</local-command-stdout>"),
            {
                "type": "user",
                "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]},
            },
        ],
    )

    found = [(m.cue.path, m.cue.query, m.link.rsplit(":", 1)[1]) for m in moments(transcript)]

    assert found == [
        ("prompt", "fix the build", "1"),
        ("install", "pip install leftpad", "2"),
        ("failure", "make: *** [all] Error 2", "5"),
        ("test_output", "1 failed, 2 passed in 0.12s", "7"),
        ("edit", "src/app.py", "8"),
    ]


def test_a_spool_gives_installs_failures_and_edits(tmp_path: Path) -> None:
    spool = write_jsonl(
        tmp_path / "spool.jsonl",
        [
            {"tool": "Bash", "command": "npm install leftpad", "exit_code": 0, "at": "t"},
            {"tool": "Bash", "command": "make", "exit_code": 2, "at": "t"},
            {"tool": "Bash", "command": "make", "exit_code": None, "at": "t"},
            {"tool": "Edit", "text": "x = 1", "path": "src/app.py", "at": "t"},
            {"tool": "Edit", "removed": "x = 0", "path": "src/app.py", "at": "t"},
            {"turn_end": True, "at": "t"},
        ],
    )

    assert [(m.cue.path, m.cue.query) for m in moments(spool)] == [
        ("install", "npm install leftpad"),
        ("failure", "make"),
        ("edit", "src/app.py"),
    ]


def test_replay_reports_where_each_path_would_fire_and_logs_nothing(
    db: psycopg.Connection, reporter: uuid.UUID, tmp_path: Path
) -> None:
    failing, asked = word(), word()
    failed_entry = factories.entry(db, reporter, symptom=f"{failing} broke the build")
    asked_entry = factories.entry(db, reporter, symptom=f"{asked} is slow")
    transcript = write_jsonl(
        tmp_path / "recorded.jsonl",
        [
            prompt(f"why is {asked}"),
            call("a", "Bash", command="make"),
            result("a", f"{failing} broke the build", error=True),
            call("b", "Bash", command="make"),
            result("b", f"{failing} broke the build", error=True),  # pushed once per session
        ],
    )
    before = db.execute("SELECT count(*) FROM retrievals").fetchone()
    config = InjectionConfig(holdout_rate=0.0)
    with_prompts = replace(
        config, paths={**config.paths, "prompt": PathConfig(enabled=True, min_score=0.3)}
    )

    fired = replay(db, [transcript], with_prompts)

    assert [(f.link, f.entry_ids) for f in fired["failure"]] == [
        (f"{transcript}:3", (failed_entry,))
    ]
    assert [f.entry_ids for f in fired["prompt"]] == [(asked_entry,)]
    assert db.execute("SELECT count(*) FROM retrievals").fetchone() == before
    assert replay(db, [transcript], config).keys() == {"failure"}  # prompt is off by default
    text = report(fired)
    tokens = fired["failure"][0].tokens
    assert f"failure: would fire 1 times, 1 entries, {tokens} tokens" in text
    assert f"  {transcript}:3  {str(failed_entry)[:8]}  ({tokens} tokens)" in text
    assert "install: would fire 0 times" in text
    assert "stop: not replayed" in text


# ---------------------------------------------------------------- the per-path report


def only_this_tests_rows(db: psycopg.Connection) -> None:
    """Move rows other tests committed out of the 30-day window, inside this rolled-back test."""
    db.execute("UPDATE retrievals SET created_at = created_at - interval '1 year'")


def pushed(
    db: psycopg.Connection, reporter: uuid.UUID, path: str, *, injected: bool, tokens: int
) -> uuid.UUID:
    """A push of a fresh entry costing `tokens` after it; return the retrieval id.

    A shown push's cost is its outcome's; a held-out push's outcome never counts (MIT-991), so
    its cost is its holdout check's.
    """
    entry_id = factories.entry(db, reporter)
    outcome_id = factories.outcome(db, entry_id, reporter, tokens=(tokens, 0))
    row = db.execute(
        "UPDATE retrievals SET path = %s, injected = %s, tokens_injected = 50 "
        "WHERE id = (SELECT retrieval_id FROM outcomes WHERE id = %s) RETURNING id",
        (path, injected, outcome_id),
    ).fetchone()
    assert row is not None
    retrieval_id: uuid.UUID = row[0]
    if not injected:
        db.execute(
            "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version, "
            "tokens_after, used_for_credit) VALUES (%s, 'holdout', 'test', %s, false)",
            (retrieval_id, tokens),
        )
    return retrieval_id


def seed_paths(db: psycopg.Connection, reporter: uuid.UUID) -> None:
    """failure: two injected (1,000 and 3,000 tokens after), one held out (10,000 after)."""
    only_this_tests_rows(db)
    pushed(db, reporter, "failure", injected=True, tokens=1000)
    harmed = pushed(db, reporter, "failure", injected=True, tokens=3000)
    held = pushed(db, reporter, "failure", injected=False, tokens=10000)
    # A credited harmful verdict on a shown row; uncredited verdicts never count. The held-out
    # row's verdict, written while it was still injected, is saved again: a held-out row's
    # verdicts are never credited (MIT-958).
    db.execute(
        "UPDATE attribution_verdicts SET result = 'harmful' WHERE retrieval_id = %s", (harmed,)
    )
    db.execute("UPDATE attribution_verdicts SET result = result WHERE retrieval_id = %s", (held,))
    db.execute(
        "INSERT INTO attribution_verdicts (retrieval_id, attribution_model, model_version, "
        "result, used_for_credit) VALUES (%s, 'llm_judge', 'test', 'helpful', false)",
        (held,),
    )
    pushed(db, reporter, "install", injected=True, tokens=500)


def by_path(db: psycopg.Connection) -> dict[str, dict[str, Any]]:
    return {row["path"]: row for row in insights.path_report(db)}


def test_the_report_counts_each_path_with_credited_verdicts_and_net_tokens(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    seed_paths(db, reporter)

    paths = by_path(db)

    assert list(paths)[:2] == ["search", "failure"]
    failure = paths["failure"]
    assert (failure["fired"], failure["injected"], failure["held_out"]) == (3, 2, 1)
    assert failure["tokens_injected"] == 100  # held-out rows inject nothing
    # The factory's outcome is tests_passed and used: diff_check, credited, says helpful.
    assert (failure["helpful"], failure["harmful"], failure["ignored"]) == (1, 1, 0)
    assert failure["net_tokens"] == (10000 - 2000) * 2
    assert paths["install"]["net_tokens"] is None  # nothing held out to compare with
    assert paths["subagent"]["fired"] == 0


@pytest.fixture
def cli_on_db(db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def test_connection() -> Iterator[psycopg.Connection]:
        yield db

    monkeypatch.setattr("commons.cli.main.connect", test_connection)


@pytest.mark.usefixtures("cli_on_db")
def test_commons_report_prints_the_figures_and_exports_them_as_json(
    db: psycopg.Connection, reporter: uuid.UUID, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_paths(db, reporter)

    assert main(["report", "--json"]) == 0
    exported = json.loads(capsys.readouterr().out)
    assert main(["report"]) == 0
    text = capsys.readouterr().out

    assert exported["window_days"] == 30
    assert exported["paths"] == insights.path_report(db)
    failure = next(row for row in exported["paths"] if row["path"] == "failure")
    assert failure["net_tokens"] == 16000
    assert "querying paths, last 30 days" in text
    assert "entries flagged as decaying" in text
    [line] = [line for line in text.splitlines() if line.split()[:1] == ["install"]]
    assert line.split() == ["install", "1", "1", "0", "50", "1", "0", "0", "-", "-"]


def test_the_dashboard_shows_the_querying_paths(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    seed_paths(db, reporter)

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    client = TestClient(web.build_app(test_connection), base_url="http://127.0.0.1:8765")
    page = " ".join(client.get("/paths").text.split())

    assert 'href="/paths" class="active"' in page
    assert (
        '<td class="mono">failure</td><td class="num">3</td><td class="num">2</td>'
        '<td class="num">1</td> <td class="num">100</td><td class="num">1</td>'
        '<td class="num">1</td><td class="num">0</td> <td class="num">16000</td>'
    ) in page
    assert '<td class="mono">install</td>' in page
    assert '<td class="num">\u2013</td>' in page
