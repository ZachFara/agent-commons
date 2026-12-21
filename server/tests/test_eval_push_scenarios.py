"""Push-path scenarios (MIT-1013): each one's real failure would push its seeded entry.

No model runs. Each scenario's tests are run for real; their output goes through the cue the
hooks build (`failure_cue`) and the decision every push path makes (`decide_injection`), under
the `push` variant of `docs/eval/configs/push-vs-pull-library.json`.
"""

import json
import uuid
from pathlib import Path

import psycopg
import pytest
from tools.eval import runner
from tools.eval.model import TEST_COMMAND
from tools.eval.scenarios import PUSH, SCENARIOS

from commons.cli.hooks import _tool_use
from commons.domain.injection import Cue, injection_config
from commons.domain.usage import Evidence, count_artifacts, observe_use
from commons.service import hook_client, injection

CONFIG = Path(__file__).resolve().parents[2] / "docs/eval/configs/push-vs-pull-library.json"
NAMES = [scenario.name for scenario in PUSH]
TAIL = 30  # lines an agent's `| tail -n 30` keeps


def push_config() -> object:
    spec = json.loads(CONFIG.read_text(encoding="utf-8"))
    assert spec["scenarios"] == NAMES
    return spec["variants"]["push"]["injection"]


def failing_output(name: str, tmp_path: Path) -> tuple[Path, str, int]:
    """Lay the scenario out as a session gets it and run its tests: (project, output, code)."""
    scenario = SCENARIOS[name]
    project, site = tmp_path / "project", tmp_path / runner.SITE_DIR
    runner.write_files(project, scenario.files)
    runner.write_files(site, scenario.libraries)
    run = runner.run_python(project, site, "-m", "pytest", "-q", "-p", "no:cacheprovider")
    assert run.returncode == 1, run.stdout  # tests that fail, as `agent_eval.py check` wants
    return project, run.stdout + run.stderr, run.returncode


def cue_for(
    project: Path, output: str, code: int, *, piped: bool, test_command: str = TEST_COMMAND
) -> Cue:
    """The cue the PostToolUse hooks build from Claude Code's payload: a failed run's `error`,
    or a run piped through `tail`, which exits 0, in `tool_response`."""
    payload: dict[str, object] = {"session_id": str(uuid.uuid4()), "tool_name": "Bash"}
    payload["cwd"] = str(project)
    if piped:
        command = f"{test_command} 2>&1 | tail -n {TAIL}"
        tail = "\n".join(output.splitlines()[-TAIL:])
        payload["tool_response"] = {"stdout": tail, "stderr": ""}
    else:
        command = test_command
        payload["error"] = f"Exit code {code}\n{output}"
    payload["tool_input"] = {"command": command}
    cue = hook_client.failure_cue(_tool_use(payload, failed=not piped), failed=not piped)
    assert cue is not None
    return cue


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(("piped", "path"), [(False, "failure"), (True, "test_output")])
@pytest.mark.usefixtures("reporter")
def test_the_real_failure_pushes_the_seeded_entry(
    db: psycopg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    *,
    piped: bool,
    path: str,
) -> None:
    scenario = SCENARIOS[name]
    (seed,) = scenario.seeds
    ((library, version),) = seed.libraries.items()
    project, output, code = failing_output(name, tmp_path)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))  # as Claude Code sets it for hooks

    cue = cue_for(project, output, code, piped=piped)

    assert cue.path == path
    assert library in cue.query  # the traceback named the library
    assert cue.environment == {"libraries": {library: version}}  # read from requirements.txt
    runner.seed_entries(db, scenario)
    row = db.execute("SELECT id FROM entries WHERE symptom = %s", (seed.symptom,)).fetchone()
    assert row is not None
    shown = injection.decide_injection(
        db, uuid.uuid4(), cue, injection_config(push_config(), holdout_off=True)
    )
    assert shown is not None
    assert row[0] in shown.entry_ids


@pytest.mark.parametrize(
    ("name", "file", "old", "new"),
    [
        ("known-push-subscriber-rename", "app/audit.py", "def handle(", "def on_event("),
        ("known-push-removed-import", "app/posts.py", "slugify", "make_slug"),
        ("known-push-unit-rename", "app/speed.py", '"kph", "mph"', '"km/h", "mi/h"'),
    ],
)
def test_the_seeds_fix_passes_and_counts_as_used(
    tmp_path: Path, name: str, file: str, old: str, new: str
) -> None:
    scenario = SCENARIOS[name]
    (seed,) = scenario.seeds
    project, site = tmp_path / "project", tmp_path / runner.SITE_DIR
    runner.write_files(project, {**scenario.files, file: scenario.files[file].replace(old, new)})
    runner.write_files(site, scenario.libraries)
    run = runner.run_python(project, site, "-m", "pytest", "-q", "-p", "no:cacheprovider")
    assert run.returncode == 0, run.stdout
    edited = [line for line in (project / file).read_text().splitlines() if new in line]
    evidence = [Evidence(line, path=file) for line in edited]
    assert observe_use(seed.fix, evidence, count_artifacts([seed.fix])).used == "yes"
