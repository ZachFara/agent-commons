"""Environment generalization and the minimum-contributors rule before sharing (MIT-970)."""

import base64
import json
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from fastmcp import FastMCP
from starlette.testclient import TestClient

import factories
from commons.cli.main import main
from commons.domain.keys import KeyOptions
from commons.mcp.server import build_server
from commons.privacy.environment import (
    coarsen,
    family_version,
    fix_library,
    generalize_environment,
    public_names,
    shared_libraries,
    shown_environment,
)
from commons.service import environments
from commons.service.keys import create_key, issue_key
from commons.store.connection import Connection
from commons.store.environments import reporters_per_environment
from commons.store.reporters import upsert_reporter
from commons.web.app import build_app
from mcp_client import call
from test_hosted_mcp import call_http

PUBLIC = {"requests", "numpy", "jinja2", "pytest", "typescript", "@types/node"}

# What an engineer at a company might send: internal packages, a local version suffix, a
# fork's pre-release, paths, the host and the org.
INTERNAL = {
    "language": "Python 3.11.7 (CPython)",
    "os": "Ubuntu 22.04.3 LTS (acme-build-07)",
    "tool": "pytest 8.3.2",
    "libraries": {
        "requests": "2.31.0+acme.3",
        "NumPy": ">=1.26.4,<2",
        "acme-billing-core": "4.2.0",
        "acme_auth": "0.9.1",
        "@acme/ledger": "^3.1.0",
        "jinja2": "3.1.4rc1",
    },
    "python_path": "/home/jdoe/work/acme/.venv/bin/python",
    "hostname": "jdoe-mbp.corp.acme.com",
    "org": "Acme Payments",
}


def test_internal_packages_paths_and_hosts_are_dropped() -> None:
    general = generalize_environment(INTERNAL, PUBLIC)
    assert general == {
        "language": "python 3.11",
        "tool": "pytest 8.3",
        "os": "linux",
        "libraries": {"requests": "2.31", "NumPy": "1.26", "jinja2": "3.1"},
    }
    assert "acme" not in json.dumps(general).lower()


def test_only_the_library_the_fix_is_about_keeps_its_exact_release() -> None:
    general = generalize_environment(INTERNAL, PUBLIC, fix_library="requests")
    libraries = general["libraries"]
    assert isinstance(libraries, dict)
    # Exact, but without the `+acme.3` local suffix, which names the company.
    assert libraries["requests"] == "2.31.0"
    assert libraries["jinja2"] == "3.1"


def test_the_fix_library_is_kept_even_off_the_list_since_the_fix_names_it() -> None:
    env = {"libraries": {"whenever": "0.11.0", "acme-tz": "1.2.3"}}
    assert generalize_environment(env, set(), fix_library="whenever") == {
        "libraries": {"whenever": "0.11.0"}
    }


def test_unusual_versions_bucket_or_drop() -> None:
    env = {
        "libraries": {
            "numpy": "v2",
            "requests": "git+https://git.acme.internal/forks/requests@main",
            "typescript": "~5.4.0-beta",
            "@types/node": "20.11.5",
        },
        "tool": "acmectl 1.2",
        "os": "Plan 9",
    }
    assert generalize_environment(env, PUBLIC) == {
        "libraries": {"numpy": "2", "typescript": "5.4", "@types/node": "20.11"}
    }


def test_language_and_tool_names_parse_leniently() -> None:
    assert family_version("python3.12") == "python 3.12"
    assert family_version("Node.js 20.11") == "node 20.11"
    assert family_version("node.js 20.x") == "node 20"
    assert family_version("gcc-13") == "gcc 13"
    assert family_version("/home/jdoe/bin/python3.12") is None
    assert family_version("pre-commit 3.7.0") == "pre-commit 3.7"
    assert family_version("pip_tools v7.4") == "pip-tools 7.4"
    # The version must follow the name: these 18 and 20 are node's, not the language's.
    assert family_version("javascript (node 18)") is None
    assert family_version("TypeScript (Node 20)") is None
    # A hyphenated name parses; whether a tool is public is _common_tool's call.
    assert generalize_environment({"tool": "acme-lang 1.0"}, PUBLIC) == {}


def test_an_uncommon_tool_is_dropped_even_alone() -> None:
    # Its name can identify the company (an internal CLI), so it never reaches a shared store.
    assert generalize_environment({"tool": "acmectl 1.2"}, PUBLIC) == {}
    assert generalize_environment({"tool": "acmectl 1.2", "language": "go1.22"}, PUBLIC) == {
        "language": "go 1.22"
    }


def test_only_public_languages_are_kept() -> None:
    assert generalize_environment({"language": "acmescript 2.1"}, PUBLIC) == {}
    # Trailing text after a glued version, or a wide tool-style name, doesn't parse as a language.
    assert generalize_environment({"language": "python3.12-acme"}, PUBLIC) == {}
    assert generalize_environment({"language": "acme.lang 1.0"}, PUBLIC) == {}
    assert generalize_environment({"language": "python 3.12 acme-fork"}, PUBLIC) == {
        "language": "python 3.12"
    }
    assert generalize_environment({"language": "TypeScript 5.4"}, PUBLIC) == {
        "language": "typescript 5.4"
    }
    # The coarse view, also shown for entries stored before generalization, has the same gate.
    assert coarsen({"language": "acmescript 2.1", "os": "linux"}) == {"os": "linux"}


def test_fix_library_is_the_one_named_first_in_the_fix() -> None:
    names = ["numpy", "jinja2", "markupsafe"]
    assert fix_library("Pin MarkupSafe below 2.1; jinja2 3.0 needs it.", names) == "markupsafe"
    assert fix_library("Upgrade everything.", names) is None
    assert fix_library("Use numpy-financial instead.", ["numpy"]) is None


def test_the_k_rule_shows_rare_combinations_coarser() -> None:
    env = {"language": "python 3.12", "os": "linux", "libraries": {"numpy": "2.1"}}
    assert shown_environment(env, 3) == env
    assert shown_environment(env, 2) == {"language": "python", "os": "linux"}
    assert shown_environment(env, 1, minimum=1) == env
    assert coarsen(INTERNAL) == {"language": "python", "os": "linux"}


def test_min_contributors_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert environments.min_contributors() == 3
    monkeypatch.setenv("COMMONS_MIN_CONTRIBUTORS", "5")
    assert environments.min_contributors() == 5
    monkeypatch.setenv("COMMONS_MIN_CONTRIBUTORS", "0")
    with pytest.raises(Exception, match="positive"):
        environments.min_contributors()


def unique_env(library: str = "") -> dict[str, object]:
    """An environment no other test's entries share (the session database is shared)."""
    return {
        "language": "python 3.12",
        "libraries": {library or f"lib{uuid.uuid4().hex[:8]}": "1.0"},
    }


def reporters(
    db: psycopg.Connection, count: int, *, test: bool = False, age: timedelta = timedelta(days=60)
) -> list[uuid.UUID]:
    """Reporters with a track record by default: an agent key (or only a test key) and `age`."""
    made = []
    for _ in range(count):
        pseudonym = f"k-{uuid.uuid4().hex[:8]}"
        made.append(upsert_reporter(db, pseudonym, "entry"))
        issue_key(db, pseudonym, "agent", KeyOptions(test=test))
    db.execute("UPDATE reporters SET created_at = now() - %s WHERE id = ANY(%s)", (age, made))
    return made


def test_reporters_are_counted_per_environment(db: psycopg.Connection) -> None:
    shared, rare = unique_env(), unique_env()
    first, second, third = reporters(db, 3)
    for who in (first, second, third, third):
        factories.entry(db, who, environment=shared)
    factories.entry(db, first, environment=rare)
    factories.entry(db, second, environment=rare)
    assert environments.shown(db, [shared, rare, unique_env()]) == [
        shared,
        {"language": "python"},
        {"language": "python"},
    ]


def test_junk_entries_from_fresh_keys_dont_raise_the_count(db: psycopg.Connection) -> None:
    env = unique_env()
    first, second = reporters(db, 2)
    for who in (first, second):
        factories.entry(db, who, environment=env)
    fresh = reporters(db, 3, age=timedelta(days=1))
    test_only = reporters(db, 1, test=True)
    suspended = reporters(db, 1)
    db.execute("UPDATE reporters SET suspended_at = now() WHERE id = %s", (suspended[0],))
    for who in [*fresh, *test_only, *suspended]:
        factories.entry(db, who, environment=env)
    # A trusted reporter's entries that aren't approved and live don't count either.
    [third] = reporters(db, 1)
    for status in ("pending", "rejected", "retired"):
        factories.entry(db, third, environment=env, status=status)
    successor = factories.entry(db, first)
    factories.entry(db, third, environment=env, superseded_by=successor)
    gone = datetime.now(UTC)
    factories.entry(db, third, environment=env, deleted_at=gone, symptom="", cause="", fix="")
    assert reporters_per_environment(db, [env], timedelta(days=30)) == [2]
    assert environments.shown(db, [env]) == [{"language": "python"}]
    factories.entry(db, third, environment=env)
    assert environments.shown(db, [env]) == [env]


@pytest.fixture
def hosted(db: psycopg.Connection) -> FastMCP:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return build_server(test_connection, hosted=True, capture=True)  # /capture/mcp: every tool


def proposal(env: Mapping[str, object]) -> dict[str, Any]:
    return {
        "symptom": f"generalizecheck {uuid.uuid4().hex[:6]} fails",
        "environment": env,
        "cause": "requests 2.31 changed the default timeout.",
        "fix": "Pass timeout= to requests.get explicitly.",
        "domains": ["test"],
        "task_id": str(uuid.uuid4()),
    }


def stored_env(db: psycopg.Connection, entry_id: str) -> object:
    row = db.execute("SELECT environment FROM entries WHERE id = %s", (entry_id,)).fetchone()
    assert row
    return row[0]


def test_a_hosted_propose_stores_the_generalized_environment(
    hosted: FastMCP, db: psycopg.Connection
) -> None:
    db.execute(
        "INSERT INTO public_packages (name, source) VALUES ('numpy', 'pypi') ON CONFLICT DO NOTHING"
    )
    key = create_key(db, "gen-hosted", admin=False)
    env = {
        "language": "python 3.12.1",
        "libraries": {"requests": "2.31.0", "numpy": "1.26.4", "acme-billing-core": "4.2.0"},
        "cwd": "/Users/jdoe/acme/billing",
    }
    result = call_http(hosted, key, "propose", proposal(env))
    assert stored_env(db, result["entry_id"]) == {
        "language": "python 3.12",
        # requests is what the fix is about: exact, though off the (test) list.
        "libraries": {"requests": "2.31.0", "numpy": "1.26"},
    }


@pytest.mark.parametrize(
    ("env", "stored"),
    [
        ({"tool": "docker 27.3.1"}, {"tool": "docker 27.3"}),
        # The shipped propose example's tool (agent_text.APP_EXAMPLE).
        ({"tool": "cronie 1.7.2"}, {"tool": "cronie 1.7"}),
        ({"language": "python3.12"}, {"language": "python 3.12"}),
        ({"language": "Node.js 20.x", "os": "macOS 15"}, {"language": "node 20", "os": "macos"}),
    ],
)
def test_a_hosted_propose_keeps_something_versioned(
    hosted: FastMCP, db: psycopg.Connection, env: dict[str, object], stored: dict[str, object]
) -> None:
    key = create_key(db, "gen-versioned", admin=False)
    result = call_http(hosted, key, "propose", proposal(env))
    assert stored_env(db, result["entry_id"]) == stored


def test_a_hosted_propose_keeps_a_public_hyphenated_tool(
    hosted: FastMCP, db: psycopg.Connection
) -> None:
    db.execute(
        "INSERT INTO public_packages (name, source) VALUES ('pre-commit', 'pypi')"
        " ON CONFLICT DO NOTHING"
    )
    key = create_key(db, "gen-hyphen", admin=False)
    result = call_http(hosted, key, "propose", proposal({"tool": "pre-commit 3.7.0"}))
    assert stored_env(db, result["entry_id"]) == {"tool": "pre-commit 3.7"}


@pytest.mark.parametrize(
    "env", [{"libraries": {"acme-billing-core": "4.2.0"}}, {"tool": "acmectl 1.2"}]
)
def test_a_hosted_propose_of_internal_names_only_is_rejected(
    hosted: FastMCP, db: psycopg.Connection, env: dict[str, object]
) -> None:
    key = create_key(db, "gen-internal", admin=False)
    result = call_http(hosted, key, "propose", proposal(env))
    assert result["error"]["code"] == "invalid_input"
    assert "internal names are dropped" in result["error"]["message"]


def test_a_local_propose_keeps_the_environment(
    server: FastMCP, db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    del reporter
    env = {"language": "python 3.12.1", "libraries": {"acme-billing-core": "4.2.0"}}
    result = call(server, "propose", proposal(env))
    assert stored_env(db, result["entry_id"]) == env


def test_hosted_search_applies_the_k_rule(hosted: FastMCP, db: psycopg.Connection) -> None:
    word = f"krule{uuid.uuid4().hex[:6]}"
    shared, rare = unique_env(), unique_env()
    for who in reporters(db, 3):
        factories.entry(db, who, symptom=f"{word} shared error", environment=shared)
    factories.entry(db, reporters(db, 1)[0], symptom=f"{word} rare error", environment=rare)
    key = create_key(db, "krule-searcher", admin=False)
    found = call_http(hosted, key, "commons_search", {"query": word, "task_id": str(uuid.uuid4())})
    shown = {hit["symptom"]: hit["environment"] for hit in found["data"]}
    assert shown[f"{word} shared error"] == shared
    assert shown[f"{word} rare error"] == {"language": "python"}


def test_a_coarsened_score_doesnt_reveal_library_versions(
    hosted: FastMCP, db: psycopg.Connection
) -> None:
    word = f"kscore{uuid.uuid4().hex[:6]}"
    library = f"lib{uuid.uuid4().hex[:8]}"
    shared, rare = unique_env(library), {"language": "python 3.12", "libraries": {library: "2.4"}}
    for who in reporters(db, 3):
        factories.entry(db, who, symptom=f"{word} shared error", environment=shared)
    factories.entry(db, reporters(db, 1)[0], symptom=f"{word} rare error", environment=rare)
    key = create_key(db, "kscore-searcher", admin=False)

    def scores(version: str) -> dict[str, float]:
        env = {"libraries": {library: version}}
        args = {"query": word, "task_id": str(uuid.uuid4()), "environment": env}
        found = call_http(hosted, key, "commons_search", args)
        return {hit["symptom"]: hit["score"] for hit in found["data"]}

    on_rare, on_shared = scores("2.4"), scores("1.0")
    # The shared entry is shown whole, so its score still follows the caller's version...
    assert on_shared[f"{word} shared error"] > on_rare[f"{word} shared error"]
    # ...but the coarsened one scores the same whichever version the caller sends.
    assert on_rare[f"{word} rare error"] == on_shared[f"{word} rare error"]


def test_local_search_shows_the_whole_environment(
    server: FastMCP, db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    word = f"krulelocal{uuid.uuid4().hex[:6]}"
    rare = unique_env()
    factories.entry(db, reporter, symptom=f"{word} error", environment=rare)
    found = call(server, "commons_search", {"query": word, "task_id": str(uuid.uuid4())})
    assert [hit["environment"] for hit in found["data"]] == [rare]


def test_the_hosted_dashboard_shows_a_rare_environment_coarser(db: psycopg.Connection) -> None:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    library = f"lib{uuid.uuid4().hex[:8]}"
    entry_id = factories.entry(db, reporters(db, 1)[0], environment=unique_env(library))
    key = create_key(db, "krule-admin", admin=True)
    token = base64.b64encode(f"admin:{key}".encode()).decode()
    client = TestClient(
        build_app(test_connection, hosted=True),
        base_url="https://commons.example",
        headers={"authorization": f"Basic {token}"},
    )
    page = client.get(f"/entries/{entry_id}").text
    assert "environment" in page
    assert library not in page


@pytest.fixture
def cli_on_db(db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the CLI on the test's rolled-back connection."""

    @contextmanager
    def test_connection() -> Iterator[psycopg.Connection]:
        yield db

    monkeypatch.setattr("commons.cli.main.connect", test_connection)


@pytest.mark.usefixtures("cli_on_db")
def test_export_applies_the_k_rule(
    db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    shared, rare = unique_env(), unique_env()
    ids = [factories.entry(db, who, environment=shared) for who in reporters(db, 3)]
    ids.append(factories.entry(db, reporters(db, 1)[0], environment=rare))
    pending = factories.entry(db, reporters(db, 1)[0], status="pending")
    assert main(["export"]) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    exported = {line["id"]: line for line in lines}
    assert [exported[str(i)]["environment"] for i in ids] == [
        shared,
        shared,
        shared,
        {"language": "python"},
    ]
    assert str(pending) not in exported
    assert set(exported[str(ids[0])]) == {
        "id", "created_at", "symptom", "environment", "cause", "fix", "repro", "domains"
    }  # fmt: skip


@pytest.mark.usefixtures("cli_on_db")
def test_refresh_packages_stores_both_lists_at_most_daily(
    db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    lists = {
        environments.PYPI_TOP: json.dumps(
            {"rows": [{"project": "Typing_Extensions"}, {"project": "requests"}]}
        ),
        environments.NPM_TOP: "export const top = [\n  'semver',\n  '@types/node',\n]\n",
    }
    monkeypatch.setattr(environments, "fetch_text", lists.__getitem__)
    assert main(["admin", "refresh-packages", "--force"]) == 0
    assert "stored 4" in capsys.readouterr().out
    rows = sorted(db.execute("SELECT name, source FROM public_packages").fetchall())
    assert rows == [
        ("@types/node", "npm"),
        ("requests", "pypi"),
        ("semver", "npm"),
        ("typing-extensions", "pypi"),
    ]
    assert main(["admin", "refresh-packages"]) == 0
    assert "nothing fetched" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("spec", "kept"),
    [
        (">=2.31,<3", ">=2.31,<3"),
        ("^18.2.0", "^18.2.0"),
        ("  ~= 1.4 ", "~= 1.4"),
        ("latest", "latest"),
        ("", ""),
        ("@ git+https://user:ghp_token@github.com/acme/x.git", None),
        ("git+ssh://git@github.com/acme/x.git", None),
        ("file:../x", None),
        ("workspace:*", None),
        ("npm:other@1.0.0", None),
        ("https://registry.acme.internal/x-1.0.tgz", None),
        ("../local/pkg", None),
        ("1.0+acme.internal", None),
        (">=1.2.3 <2.0.0", ">=1.2.3 <2.0.0"),
        ("^1.0.0 || ^2.0.0", "^1.0.0 || ^2.0.0"),
        ("1.x", "1.x"),
        ("v2.0.0-rc.1", "v2.0.0-rc.1"),
        ("2.0.0-acme.3", None),  # a free-form pre-release can name a company
        ("deploy acme ledger", None),  # prose: any word but `latest` may be an internal name
        ("2.43 acme", None),
        ("--project acme-ledger", None),
    ],
)
def test_a_cue_keeps_only_plain_version_specs(spec: str, kept: str | None) -> None:
    """MIT-994: a direct reference (URL, path, token) drops its library before it is sent."""
    shared = shared_libraries({"x": spec}, None)
    assert shared == ({} if kept is None else {"x": kept})


def test_outside_full_trace_a_cue_keeps_only_public_names() -> None:
    libraries = {"Requests": ">=2", "acme_billing": "==1.4", 7: "1"}
    assert shared_libraries(libraries, {"requests"}) == {"Requests": ">=2"}
    assert shared_libraries(libraries, None) == {"Requests": ">=2", "acme_billing": "==1.4"}


def test_public_names_keep_only_short_normalized_names() -> None:
    names = ["requests", "@types/node", "Requests", "a" * 215, 7, "x/../y", "acme billing"]
    assert public_names(names) == frozenset({"requests", "@types/node"})
    assert public_names({"names": ["requests"]}) is None
