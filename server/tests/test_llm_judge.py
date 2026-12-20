"""Attribution model G, the LLM judge (MIT-962): blind prompt, yes/no answers, never credited."""

import io
import uuid
from pathlib import Path

import psycopg
import pytest

from commons.cli.main import main
from commons.domain.judge import (
    EXCERPT_LINES,
    RUBRIC,
    JudgedEntry,
    judge_prompt_version,
    judge_result,
    model_family,
    parse_answers,
    render_judge_prompt,
)
from hook_env import HookEnv
from test_hook_stop import Session

ENTRY = JudgedEntry("ImportError: soft_unicode", "markupsafe 2.1 removed it.", "Pin markupsafe<2.1")


def test_the_prompt_hides_the_entry_id_author_and_author_model() -> None:
    entry_id = str(uuid.uuid4())
    entry = JudgedEntry(
        ENTRY.symptom, ENTRY.cause, f"{ENTRY.fix} (from {entry_id}, by Claude-Opus-5)"
    )
    excerpt = [f"$ commons show {entry_id}", "+ /r/req.txt: markupsafe<2.1", "author: dev-ann"]
    prompt = render_judge_prompt(entry, excerpt, (entry_id, "dev-ann", "claude-opus-5"))
    assert entry_id not in prompt
    assert "dev-ann" not in prompt
    assert "claude-opus-5" not in prompt.lower()
    assert "Pin markupsafe<2.1" in prompt
    assert "markupsafe<2.1" in prompt.split("<session_after_note>")[1]
    for key, question in RUBRIC:
        assert f"{key}: {question}" in prompt


def test_the_excerpt_is_compact() -> None:
    excerpt = [f"$ step {n} " + "x" * 1000 for n in range(EXCERPT_LINES + 10)]
    prompt = render_judge_prompt(ENTRY, excerpt, ())
    assert "$ step 9 " not in prompt  # only the last EXCERPT_LINES lines
    assert f"$ step {EXCERPT_LINES + 9} " in prompt
    assert "x" * 400 not in prompt
    assert "(nothing recorded)" in render_judge_prompt(ENTRY, [], ())


def test_answers_are_read_as_yes_or_no_per_rubric_item() -> None:
    answers = parse_answers("Sure.\n**applied**: Yes\ncheck_passed: no, it failed\nextra: yes")
    assert answers == {"applied": True, "check_passed": False}
    assert judge_result(answers) == "harmful"
    assert judge_result({"applied": True, "check_passed": True}) == "helpful"
    assert judge_result({"applied": False}) == "ignored"
    assert judge_result({"applied": True}) == "unknown"
    assert judge_result({}) == "unknown"


def test_applied_but_unchecked_is_unknown_not_harmful() -> None:
    prompt = render_judge_prompt(ENTRY, ["+ /r/req.txt: markupsafe<2.1"], ())
    assert "`key: unclear`" in prompt
    assert "check ran after the change and failed" in prompt
    answers = parse_answers("applied: yes\ncheck_passed: unclear\n")
    assert answers == {"applied": True, "check_passed": None}
    assert judge_result(answers) == "unknown"


def test_model_families() -> None:
    assert model_family("claude-opus-5-5") == "anthropic"
    assert model_family("anthropic/claude-sonnet-4") == "anthropic"
    assert model_family("gpt-5") == "openai"
    assert model_family("o3-mini") == "openai"
    assert model_family("gemini-3-pro") == "google"
    assert model_family("deepseek-r1") == "deepseek"


def run(args: list[str], monkeypatch: pytest.MonkeyPatch, stdin: str = "") -> str:
    stdout = io.StringIO()
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    monkeypatch.setattr("sys.stdout", stdout)
    assert main(args) == 0
    return stdout.getvalue()


def test_the_cli_renders_the_prompt_and_records_a_verdict_never_credited(
    database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = HookEnv(database_url, tmp_path, monkeypatch)
    env.init()
    session = Session(env, database_url, tmp_path)
    session.search()
    session.tool("Edit", {"file_path": "/r/requirements.txt", "new_string": "markupsafe<2.1"})
    session.tool("Edit", {"file_path": "/r/NOTES.md", "new_string": "prose note"})
    session.tool("Bash", {"command": "pytest -q"})
    session.stop()
    with psycopg.connect(database_url) as conn:
        row = conn.execute(
            "SELECT r.id, m.name FROM retrievals r JOIN entries e ON e.id = r.entry_id "
            "JOIN models m ON m.id = e.created_by_model WHERE r.task_id = %s",
            (session.task_id,),
        ).fetchone()
    assert row is not None
    retrieval_id, author_model = str(row[0]), row[1]

    prompt = run(["judge", "prompt", retrieval_id], monkeypatch)
    assert "+ /r/requirements.txt: markupsafe<2.1" in prompt
    assert "test run `pytest -q` exited 0" in prompt
    assert "prose note" not in prompt
    assert str(session.entry_id) not in prompt
    assert env.pseudonym not in prompt

    out = run(
        ["judge", "record", retrieval_id, "--judge-model", "gpt-5"],
        monkeypatch,
        "applied: yes\ncheck_passed: yes\n",
    )
    assert "helpful" in out
    assert "warning" not in out
    out = run(
        ["judge", "record", retrieval_id, "--judge-model", author_model],
        monkeypatch,
        "applied: no\ncheck_passed: yes\n",
    )
    assert "ignored" in out
    assert "warning" in out

    version = judge_prompt_version()
    with psycopg.connect(database_url) as conn:
        verdicts = conn.execute(
            "SELECT model_version, result::text, check_passed, used_for_credit, "
            "evidence->>'same_family' FROM attribution_verdicts "
            "WHERE retrieval_id = %s AND attribution_model = 'llm_judge' ORDER BY result",
            (retrieval_id,),
        ).fetchall()
        kind = conn.execute(
            "SELECT kind::text FROM prompt_versions WHERE hash = %s", (version.hash,)
        ).fetchone()
    assert verdicts == [
        (f"{version.hash[:12]}/gpt-5", "helpful", True, False, "false"),
        (f"{version.hash[:12]}/{author_model}", "ignored", True, False, "true"),
    ]
    assert kind == ("judge",)
