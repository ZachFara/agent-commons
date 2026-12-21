"""The real scenarios' seeds (MIT-1017): would each real failure push its seed? No model runs.

Each scenario's failing test run was captured once, for real (`fixtures/real_failures.json`:
the hold-out scenarios on this machine, the GitHub tasks in their containers), with the locked
versions of the libraries its output names, as the hooks read them from the project's
lockfiles. Each test builds the hooks' cue from that output and asks `decide_injection` about
a store holding only the scenario's seed, as a session of `docs/eval/configs/real-sweep.json`
starts with. Most do not push: see docs/eval/README.md, "Real scenarios with seeds".
"""

import json
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from tools.eval import holdout, runner
from tools.eval.github_tasks import GITHUB
from tools.eval.model import Scenario
from tools.eval.scenarios import SCENARIOS as ALL
from tools.eval.upstream_seeds import SEEDED, SEEDS, seeded

from commons.domain.injection import Cue, injection_config
from commons.service import injection
from commons.service.identity import EVAL_HOLDOUT_OFF
from commons.store.migrate import apply_migrations
from conftest import ADMIN_URL
from test_eval_push_scenarios import cue_for

ROOT = Path(__file__).resolve().parents[2]
CONFIG = json.loads((ROOT / "docs/eval/configs/real-sweep.json").read_text(encoding="utf-8"))
FAILURES = json.loads(
    (Path(__file__).parent / "fixtures/real_failures.json").read_text(encoding="utf-8")
)
# Whether each real failure pushes its seed under the `push` and `push-no-index` variants, and
# under the default with failure and test_output lowered to 0.2 (both failure paths agree), and
# whether SessionStart's index of the repo's declared dependencies shows it under `push`.
# Computed 2026-12-20; a change here changes what the sweep can show.
PUSHED: dict[str, tuple[bool, bool, bool]] = {
    "real-sqlmodel-utc": (True, True, True),
    "real-whenever-ignore-dst": (True, True, True),
    "real-polars-explode-empty": (False, False, True),
    "real-py314-sqlite-params": (True, True, False),
    "real-py314-itertools-copy": (False, True, False),
    "hard-pandas-cow-subset": (False, False, True),
    "hard-sqlalchemy-autoflush": (False, False, True),
    "hard-sqlmodel-legacy-rows": (True, True, True),
    "hard-py314-lazy-annotations": (False, True, False),
    "gh-pytest-bdd-fixturedefs": (True, True, False),
    "gh-tekore-enum-missing": (False, False, False),
    "gh-pydantic-settings-signature": (True, True, True),
    "gh-pydantic-settings-validate-by-name": (False, False, True),
    "gh-mloda-join-order": (False, False, False),
    "gh-pip-tools-flag-default": (False, False, True),
    "gh-marklassian-link-labels": (False, False, True),
    "gh-mloda-duckdb-join-alias": (False, False, False),
    "gh-table-extraction-bool-form": (False, False, True),
    "gh-ultraplot-colormap-contains": (False, False, True),
}


@pytest.fixture(scope="module")
def empty_store() -> Iterator[str]:
    """A migrated database of its own with no entries, as an eval session's store starts."""
    name = f"commons_real_seeds_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        url = make_conninfo(ADMIN_URL, dbname=name)
        with psycopg.connect(url) as conn:
            apply_migrations(conn)
        yield url
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def store(
    empty_store: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[psycopg.Connection]:
    """The empty store, rolled back after the test, with the eval agent as this machine."""
    config = tmp_path / "config.json"
    config.write_text(json.dumps(runner.commons_config()), encoding="utf-8")
    monkeypatch.setenv("COMMONS_CONFIG", str(config))
    monkeypatch.setenv(EVAL_HOLDOUT_OFF, "1")  # as the runner sets it for eval sessions
    with psycopg.connect(empty_store) as conn, conn.transaction(force_rollback=True):
        yield conn


def project(name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The project as the hooks see it: its lockfile pins what the captured output names."""
    root = tmp_path / "project"
    root.mkdir()
    pins = "".join(f"{lib}=={version}\n" for lib, version in FAILURES[name]["locked"].items())
    (root / "requirements.txt").write_text(pins, encoding="utf-8")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(root))  # as Claude Code sets it for hooks
    return root


def scenario(name: str) -> Scenario:
    """The seeded variant; the retired whenever scenario has its seed but no variant."""
    return SEEDED.get(f"known-{name}") or seeded(holdout.WHENEVER_IGNORE_DST)


def seeded_entry(conn: psycopg.Connection, name: str) -> uuid.UUID:
    runner.seed_entries(conn, scenario(name))
    row = conn.execute(
        "SELECT id FROM entries WHERE symptom = %s", (SEEDS[name].symptom,)
    ).fetchone()
    assert row is not None
    entry: uuid.UUID = row[0]
    return entry


# Not a sweep variant: this table answers it. Only two more scenarios push (README).
LOW_BAR = {"holdout_rate": 0, "failure": {"min_score": 0.2}, "test_output": {"min_score": 0.2}}


def pushed(conn: psycopg.Connection, cue: Cue, variant: str) -> tuple[uuid.UUID, ...]:
    raw = LOW_BAR if variant == "low-bar" else CONFIG["variants"][variant]["injection"]
    config = injection_config(raw, holdout_off=True)
    shown = injection.decide_injection(conn, uuid.uuid4(), cue, config)
    return () if shown is None else shown.entry_ids


@pytest.mark.parametrize("name", PUSHED)
@pytest.mark.parametrize("piped", [False, True], ids=["failure", "test_output"])
def test_the_real_failure_pushes_its_seed_as_recorded(
    store: psycopg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    *,
    piped: bool,
) -> None:
    failure = FAILURES[name]
    root = project(name, tmp_path, monkeypatch)
    command = scenario(name).test_command
    cue = cue_for(root, failure["output"], failure["exit_code"], piped=piped, test_command=command)
    entry = seeded_entry(store, name)

    found = [entry in pushed(store, cue, v) for v in ("push", "push-no-index", "low-bar")]

    assert tuple(found) == (PUSHED[name][0], *PUSHED[name][:2])


@pytest.mark.parametrize("name", PUSHED)
def test_the_session_index_shows_the_seed_as_recorded(store: psycopg.Connection, name: str) -> None:
    libraries = FAILURES[name]["repo_libraries"]  # the project's declared dependencies
    entry = seeded_entry(store, name)
    cue = Cue("session_index", " ".join(libraries), {"libraries": libraries})

    assert (bool(libraries) and entry in pushed(store, cue, "push")) == PUSHED[name][2]
    assert entry not in pushed(store, cue, "push-no-index")


def test_every_real_scenario_has_a_seed_and_the_sweep_runs_each() -> None:
    real = {*holdout.HOLDOUT, *GITHUB, holdout.WHENEVER_IGNORE_DST.name}
    assert set(SEEDS) == set(PUSHED) == set(FAILURES) == real
    assert CONFIG["scenarios"] == list(SEEDED)  # all but the retired whenever scenario
    for variant in SEEDED.values():
        assert variant.name in ALL
        original = ALL[variant.name.removeprefix("known-")]
        assert (variant.files, variant.repo, variant.test_command) == (
            original.files,
            original.repo,
            original.test_command,
        )
        assert not original.seeds


@pytest.mark.parametrize("name", sorted(holdout.HOLDOUT))
def test_no_seed_text_is_in_the_project_the_agent_sees(name: str) -> None:
    seed = SEEDS[name]
    project = "\n".join(holdout.HOLDOUT[name].files.values())
    for text in (seed.symptom, seed.cause, seed.fix):
        assert text not in project
