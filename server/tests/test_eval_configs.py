"""Scenario configs (`agent_eval.py config`): each variant's features over the same sessions.

No session runs here: `arms` is replaced by a recorder.
"""

import argparse
import json
from dataclasses import replace
from pathlib import Path

import pytest
import tools.agent_eval
from tools.eval import runner
from tools.eval.scenarios import SCENARIOS

from commons.domain.injection import PUSH_PATHS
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
    for features in spec["variants"].values():
        tools.agent_eval.features_json(features)


def test_the_summary_counts_pushes_per_path_and_what_the_holdout_withheld() -> None:
    base = runner.Retrieval("e", 1, None, None, reported=False)
    shown = replace(base, path="failure", tokens=40)
    held = replace(base, path="failure", injected=False)
    searched = base
    session = replace(result("commons", None), retrievals=[shown, held, searched], recoveries=1)

    assert session.pushes() == " pushed=failure:1(40t) held=1 recoveries=1"
    assert "failure" in PUSH_PATHS
