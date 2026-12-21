"""The recovery-detection ablation (MIT-1034): replay, configurations, scores, the summary."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tools import detection_eval

from commons.domain.recoveries import TaskEvent

TEST = "uv run pytest tests/test_a.py"
FAILED = "FAILED tests/test_a.py::test_x - assert 1 == 2\n1 failed in 0.10s\n"
PASSED = "1 passed in 0.10s\n"


def bash(i: int, command: str, *, exit_code: int = 0, output: str = "") -> dict[str, Any]:
    status = "pass" if exit_code == 0 else "fail"
    return {
        "i": i,
        "kind": "bash",
        "command": command,
        "status": status,
        "exit": exit_code,
        "output": output,
    }


def edit(i: int) -> dict[str, Any]:
    return {"i": i, "kind": "edit", "tool": "Edit", "path": "src/a.py"}


def pair(item: str, later: dict[str, Any], *, same: bool) -> dict[str, Any]:
    return {
        "type": "pair",
        "id": item,
        "source": "synthetic",
        "session_file": "synthetic",
        "earlier": bash(0, TEST, exit_code=1, output=FAILED),
        "later": later,
        "between": {"edits": ["src/a.py"], "bash_writes_or_env": []},
        "final": {"same_check": same},
    }


def episode(item: str, steps: list[dict[str, Any]], **final: object) -> dict[str, Any]:
    return {
        "type": "episode",
        "id": item,
        "source": "synthetic",
        "session_file": "synthetic",
        "steps": steps,
        "final": {"recovery": False, "pass_step": None, "change_kinds": [], **final},
    }


def write_gold(folder: Path, pairs: list[dict[str, Any]], episodes: list[dict[str, Any]]) -> None:
    (folder / "gold").mkdir(parents=True)
    for name, items in (("pairs", pairs), ("episodes", episodes)):
        lines = "".join(json.dumps(item) + "\n" for item in items)
        (folder / "gold" / f"{name}.jsonl").write_text(lines, encoding="utf-8")


@pytest.fixture
def gold(tmp_path: Path) -> Path:
    folder = tmp_path / "detection-gold"
    pairs = [
        pair("p-same", bash(2, TEST, output=PASSED), same=True),
        pair("p-other", bash(2, "uv run ruff check ."), same=False),
    ]
    episodes = [
        episode(
            "e-edit",
            [bash(0, TEST, exit_code=1, output=FAILED), edit(1), bash(2, TEST, output=PASSED)],
            recovery=True,
            pass_step=2,
            change_kinds=["file_edit"],
            failed_attempts=1,
        ),
        episode(
            "e-sed",
            [
                bash(0, TEST, exit_code=1, output=FAILED),
                bash(1, "sed -i 's/1/2/' src/a.py"),
                bash(2, TEST, output=PASSED),
            ],
            recovery=True,
            pass_step=2,
            change_kinds=["bash_edit"],
            failed_attempts=1,
        ),
        episode(
            "e-flaky",
            [bash(0, TEST, exit_code=1, output=FAILED), bash(1, TEST, output=PASSED)],
            flaky=True,
        ),
    ]
    write_gold(folder, pairs, episodes)
    return folder


def scores(results: dict[str, Any], config: str, key: str) -> dict[str, Any]:
    return dict(results[config][key]["groups"]["all"])


def test_the_ablation_scores_pairs_and_episodes_under_each_configuration(
    gold: Path, tmp_path: Path
) -> None:
    out = detection_eval.run(gold, tmp_path / "summary.md")

    results = json.loads(out.read_text(encoding="utf-8"))
    assert out.parent == gold / "results"
    pairs = scores(results, "all on", "pairs/entry")
    assert (pairs["tp"], pairs["fp"], pairs["fn"], pairs["tn"]) == (1, 0, 0, 1)
    found = scores(results, "all on", "episodes/entry/mf1")
    assert (found["tp"], found["fp"], found["fn"], found["tn"]) == (2, 0, 0, 1)
    # Without Bash edits, the sed between the runs is no change: that episode is flaky.
    alone = scores(results, "command_key alone", "episodes/full_trace/mf1")
    assert alone["fn_ids"] == ["e-sed"]
    # One attempt each: min_failures 2 finds none.
    assert scores(results, "all on", "episodes/entry/mf2")["fn_ids"] == ["e-edit", "e-sed"]
    assert results["all on"]["episodes/entry/mf1"]["negatives"]["flaky"] == {
        "n": 1,
        "said_yes": [],
    }


def test_the_summary_holds_numbers_only_and_keeps_its_notes(gold: Path, tmp_path: Path) -> None:
    doc = tmp_path / "summary.md"
    doc.write_text(f"old tables\n{detection_eval.NOTES}\nWhat we learned.\n", encoding="utf-8")

    detection_eval.run(gold, doc)

    text = doc.read_text(encoding="utf-8")
    assert "old tables" not in text
    assert text.endswith(f"{detection_eval.NOTES}\nWhat we learned.\n")
    assert "| all on | 1.00 / 1.00 / 1.00 |" in text
    for raw in ("test_a", "src/a.py", "ruff", "p-same", "e-sed"):
        assert raw not in text


def test_a_pair_is_read_again_from_its_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gold excerpt may hide the failure; the hook read the whole output, and the changes."""
    monkeypatch.setenv("HOME", str(tmp_path))
    masked = f"{TEST} 2>&1 | tail -5"
    calls = [
        ("t1", masked, {"stdout": FAILED, "stderr": ""}),
        ("t2", "sed -i 's/1/2/' src/a.py", {"stdout": "", "stderr": ""}),
        ("t3", masked, {"stdout": PASSED, "stderr": ""}),
    ]
    lines = []
    for tag, command, result in calls:
        use = {"type": "tool_use", "id": tag, "name": "Bash", "input": {"command": command}}
        lines.append({"cwd": str(tmp_path), "message": {"content": [use]}})
        done = {"type": "tool_result", "tool_use_id": tag, "content": "", "is_error": False}
        lines.append({"message": {"content": [done]}, "toolUseResult": result})
    (tmp_path / "session.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    hidden = {"kind": "bash", "status": "fail_in_output", "exit": 0, "output": ""}
    item = pair("p-transcript", {**hidden, "i": 2, "tool_use_id": "t3"}, same=True)
    item |= {"session_file": "session.jsonl", "source": "real"}
    item["earlier"] = {**hidden, "i": 0, "tool_use_id": "t1"}
    transcript = detection_eval.read_transcript(tmp_path / "session.jsonl")
    with detection_eval.isolated_machine():
        replayed = detection_eval.replay_item(item, transcript)

    kinds = [event.kind for event in replayed.events["entry"]]
    assert kinds == ["test_run", "command_run", "file_change", "test_run", "command_run"]
    on = detection_eval.capture(detection_eval.EVERY, 1)
    assert detection_eval.predict(replayed, "entry", on) == (True, True)


def test_a_pair_replay_keeps_an_unknown_later_run_unknown() -> None:
    """MIT-1040: `npx eslint . || true` can't pass, so the replay can't make it pass."""
    at = datetime(2026, 12, 1, tzinfo=UTC)
    unknown = TaskEvent("command_run", at, {"at": "t", "key": "eslint .", "exit_code": None})
    failed = TaskEvent("command_run", at, {"at": "t", "key": "eslint .", "exit_code": 1})
    passed, _ = detection_eval.pair_replays([unknown], "t")
    assert passed[0].data["exit_code"] is None
    assert detection_eval.pair_replays([failed], "t")[0][0].data["exit_code"] == 0
