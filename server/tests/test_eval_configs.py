"""Scenario configs (`agent_eval.py config`): each variant's features over the same sessions.

No session runs here: `arms` is replaced by a recorder.
"""

import argparse
import json
import uuid
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
import tools.agent_eval
from tools.eval import runner
from tools.eval.scenarios import SCENARIOS

import factories
from commons.domain.injection import PUSH_PATHS
from commons.store.tasks import start_task
from test_eval_arms import result

CONFIGS = Path(__file__).resolve().parents[2] / "docs" / "eval" / "configs"


def recorded(monkeypatch: pytest.MonkeyPatch) -> list[argparse.Namespace]:
    """Replace `arms` with a recorder; return what it is called with."""
    calls: list[argparse.Namespace] = []

    def record(args: argparse.Namespace) -> int:
        calls.append(args)
        return 0

    monkeypatch.setattr(tools.agent_eval, "arms", record)
    return calls


def test_a_sessions_config_carries_its_features_and_the_capture_default() -> None:
    features = json.dumps({"injection": {"holdout_rate": 0}, "capture": {"trigger": "fork"}})

    config = runner.commons_config(capture=True, features=features)

    assert config == {
        "pseudonym": "eval-agent",
        "injection": {"holdout_rate": 0},
        "capture": {"min_failures": 1, "trigger": "fork"},
    }


@pytest.mark.parametrize(
    "raw",
    [
        {"injection": {"failur": {"enabled": False}}},  # a misspelt path
        {"injection": {}, "memories": []},  # a section the hooks don't read
        {"capture": {"enabled": "yes"}},
        [],
    ],
)
def test_features_the_hooks_would_refuse_are_refused_before_any_session(raw: object) -> None:
    with pytest.raises(ValueError, match=r"\w"):  # each names what it refused
        tools.agent_eval.features_json(raw)


def test_each_variant_runs_as_its_own_condition_with_its_features(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = recorded(monkeypatch)
    spec = {
        "condition": "smoke",
        "scenarios": ["known-silent-rename"],
        "runs": 3,
        "variants": {"on": {}, "off": {"injection": {"failure": {"enabled": False}}}},
    }
    (tmp_path / "c.json").write_text(json.dumps(spec), encoding="utf-8")

    args = argparse.Namespace(file=str(tmp_path / "c.json"), resume=False, concurrency=2)
    assert tools.agent_eval.scenario_config(args) == 0

    assert [(c.condition, c.features) for c in calls] == [
        ("smoke-on", "{}"),
        ("smoke-off", '{"injection": {"failure": {"enabled": false}}}'),
    ]
    assert all(c.scenario == ["known-silent-rename"] and c.runs == 3 for c in calls)
    assert all(c.arm == ["commons"] and c.model == ["sonnet"] for c in calls)


def test_a_variant_with_its_own_arms_runs_them_with_no_features(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = recorded(monkeypatch)
    spec = {
        "condition": "sweep",
        "scenarios": ["known-silent-rename"],
        "variants": {"off": {"arms": ["none"]}, "push": {"injection": {"holdout_rate": 0}}},
    }
    (tmp_path / "c.json").write_text(json.dumps(spec), encoding="utf-8")

    args = argparse.Namespace(file=str(tmp_path / "c.json"), resume=False, concurrency=1)
    assert tools.agent_eval.scenario_config(args) == 0

    assert [(c.condition, c.arm, c.features) for c in calls] == [
        ("sweep-off", ["none"], "{}"),
        ("sweep-push", ["commons"], '{"injection": {"holdout_rate": 0}}'),
    ]


@pytest.mark.parametrize("arms", [[], ["blind"], "none"])
def test_a_variant_with_arms_the_harness_lacks_is_refused(arms: object) -> None:
    with pytest.raises(ValueError, match="arms must be a list of"):
        tools.agent_eval.variant_run({"arms": arms}, ["commons"])


def test_a_variant_carries_its_features_to_the_hooks_arm_and_refuses_an_arm_without_hooks() -> None:
    features = {"injection": {"holdout_rate": 0}}
    arms, carried = tools.agent_eval.variant_run({"arms": ["hooks"], **features}, ["commons"])
    assert (arms, json.loads(carried)) == (["hooks"], features)
    for arms in (["none"], ["hooks", "context7"]):  # no hooks would read them: refused, not lost
        with pytest.raises(ValueError, match="no commons hooks"):
            tools.agent_eval.variant_run({"arms": arms, **features}, ["commons"])
    with pytest.raises(ValueError, match="no commons hooks"):
        tools.agent_eval.variant_run(features, ["none"])  # the config's arms, the same


def test_the_hooks_sweep_runs_the_real_sweeps_scenarios_models_and_runs() -> None:
    sweep, hooks = (
        json.loads((CONFIGS / f"{name}.json").read_text(encoding="utf-8"))
        for name in ("real-sweep", "real-sweep-hooks")
    )
    assert [hooks[key] for key in ("scenarios", "models", "runs")] == [
        sweep[key] for key in ("scenarios", "models", "runs")
    ]
    assert hooks["variants"] == {
        "push": {"arms": ["hooks"], **sweep["variants"]["push"]},
    }


def test_a_config_with_an_unknown_key_runs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = recorded(monkeypatch)
    spec = {
        "condition": "c",
        "scenarios": ["known-silent-rename"],
        "variants": {"a": {}},
        "seed": 1,
    }
    (tmp_path / "c.json").write_text(json.dumps(spec), encoding="utf-8")

    args = argparse.Namespace(file=str(tmp_path / "c.json"), resume=False, concurrency=1)
    assert tools.agent_eval.scenario_config(args) == 2
    assert calls == []


@pytest.mark.parametrize("path", sorted(CONFIGS.glob("*.json")), ids=lambda p: p.stem)
def test_every_shipped_config_is_valid(path: Path) -> None:
    spec = json.loads(path.read_text(encoding="utf-8"))
    assert set(spec) <= tools.agent_eval.CONFIG_KEYS
    assert set(spec["scenarios"]) <= set(SCENARIOS)
    for variant in spec["variants"].values():
        tools.agent_eval.variant_run(variant, spec.get("arms", ["commons"]))


def test_the_summary_counts_pushes_per_path_and_what_the_holdout_withheld() -> None:
    base = runner.Retrieval("e", 1, None, None, reported=False)
    shown = replace(base, path="failure", tokens=40)
    held = replace(base, path="failure", injected=False)
    searched = base
    pulled = replace(base, path="mcp_get")  # a pull, after the push: not a push
    session = replace(
        result("commons", None), retrievals=[shown, held, searched, pulled], recoveries=1
    )

    assert session.pushes() == " pushed=failure:1(40t) held=1 recoveries=1"
    assert "failure" in PUSH_PATHS


def test_a_result_run_with_other_features_is_not_finished(tmp_path: Path) -> None:
    """`--resume` reruns a session whose variant's features were edited under the same name."""
    job = runner.Job(SCENARIOS["known-silent-rename"], 1, features='{"injection": {}}')
    saved = asdict(replace(result("commons", None), features="{}", variant=job.variant))
    name = runner.stem("c", job.scenario.name, job.index)
    (tmp_path / f"{name}.json").write_text(json.dumps(saved), encoding="utf-8")

    assert not tools.agent_eval.finished(tmp_path, "c", job)
    assert tools.agent_eval.finished(tmp_path, "c", replace(job, features="{}"))


def test_pushes_held_out_entries_and_recoveries_are_read_from_the_store(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    entry = factories.entry(db, reporter)
    task = start_task(db, "eval-session", reporter, None)
    assert task is not None
    factories.retrieval(db, entry, reporter, task, path="failure", tokens_injected=40)
    factories.retrieval(db, entry, reporter, task, path="failure", injected=False)
    passed = datetime.now(UTC)
    db.execute(
        "INSERT INTO recoveries (task_id, check_kind, check_key_hash, matched_by, attempts, "
        "first_failed_at, passed_at, command_length, flaky, searched, subagent, "
        "capture_status) VALUES (%s, 'test', 'h', 'command_key', 2, %s, %s, 6, false, "
        "false, false, 'pending')",
        (task, passed - timedelta(minutes=5), passed),
    )

    found = runner.session_retrievals(db, {str(task)})

    assert [(r.path, r.injected, r.tokens) for r in found] == [
        ("failure", True, 40),
        ("failure", False, None),
    ]
    assert runner.session_recoveries(db, {str(task), "not-a-uuid"}) == 1
    assert runner.session_recoveries(db, {str(uuid.uuid4())}) == 0
