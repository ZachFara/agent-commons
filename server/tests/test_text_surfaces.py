"""Every place an LLM reads our text is registered, snapshotted and red-teamed (MIT-967).

Every prompt lives in `commons/prompts/` (MIT-1028). `docs/text-surfaces.md` is the registry:
its table rows name each prompt as `<file>.toml:<key>` or `plugin/<path>`, and
`prompts/versions.json` holds each prompt's version ID.
"""

import ast
import asyncio
import hashlib
import importlib.util
import json
import re
import tomllib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType
from typing import Any, get_args

import psycopg
import pytest
from fastmcp import Client, FastMCP

import factories
from commons.domain import judge
from commons.domain import reviews as review_domain
from commons.domain.prompts import PROMPTS, PromptKind, prompt_version
from commons.mcp import server as mcp_server
from commons.mcp.server import UNTRUSTED_NOTE, build_server
from commons.service import agent_text
from commons.store.connection import Connection
from commons.store.prompt_versions import prompt_version_id
from mcp_client import call

TESTS = Path(__file__).parent
INVENTORY = TESTS.parents[1] / "docs" / "text-surfaces.md"
SERVER_TEXTS = TESTS / "server_texts.json"
VERSIONS = PROMPTS / "versions.json"
PLUGIN = TESTS.parents[1] / "client" / "plugin"
CASES: list[dict[str, str]] = json.loads(
    (TESTS / "injection_cases.json").read_text(encoding="utf-8")
)
# Modules that name prompts and build variants from them. Their prose belongs in prompts/.
TEMPLATE_MODULES: tuple[ModuleType, ...] = (agent_text, mcp_server, judge, review_domain)
# A string literal this long at a template module's top level is prose, not a label or anchor.
PROSE_CHARS = 40
# The entry fields a contributor writes and every response shows.
PLANTED = ("symptom", "cause", "fix", "repro")


def prompts() -> dict[str, object]:
    """Every prompt in the folder: `<file>.toml:<key>` for each top-level key, and `plugin/...`."""
    found: dict[str, object] = {}
    for path in sorted(PROMPTS.glob("*.toml")):
        for key, value in tomllib.loads(path.read_text(encoding="utf-8")).items():
            found[f"{path.name}:{key}"] = value
    for path in sorted((PROMPTS / "plugin").rglob("*.md")):
        found[path.relative_to(PROMPTS).as_posix()] = path.read_text(encoding="utf-8")
    return found


def version_id(value: object) -> str:
    """A prompt's version ID: the first 12 hex characters of the SHA-256 of its canonical JSON."""
    canonical = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


def version_ids() -> dict[str, str]:
    """What `prompts/versions.json` should hold; re-capture it with this after a text changes."""
    return {name: version_id(value) for name, value in prompts().items()}


def registered() -> set[str]:
    """Every prompt the inventory's table rows name."""
    pattern = re.compile(r"`([\w-]+\.toml:\w+|plugin/[\w./-]+)`")
    rows = [line for line in INVENTORY.read_text(encoding="utf-8").splitlines() if line[:1] == "|"]
    return {match for line in rows for match in pattern.findall(line)}


def test_every_prompt_is_a_registered_surface() -> None:
    missing = sorted(set(prompts()) - registered())
    assert not missing, f"add these to a table in docs/text-surfaces.md: {missing}"


def test_every_registered_surface_still_exists() -> None:
    stale = sorted(registered() - set(prompts()))
    assert not stale, f"docs/text-surfaces.md names prompts that are gone: {stale}"


def test_every_prompt_has_its_version_id() -> None:
    """Fails on any changed character, on purpose: re-capture versions.json with `version_ids`."""
    assert json.loads(VERSIONS.read_text(encoding="utf-8")) == version_ids()


def test_a_changed_character_is_a_new_version_id() -> None:
    assert version_id("Commons C-{id}") != version_id("Commons C-{id} ")
    assert version_id({"a": "x", "b": "y"}) == version_id({"b": "y", "a": "x"})


def test_the_plugin_ships_the_prompts_folders_texts() -> None:
    copies = sorted(path.relative_to(PLUGIN) for path in PLUGIN.rglob("*.md"))
    sources = sorted(
        path.relative_to(PROMPTS / "plugin") for path in (PROMPTS / "plugin").rglob("*.md")
    )
    assert [path for path in copies if path.name != "README.md"] == sources
    for path in sources:
        source = (PROMPTS / "plugin" / path).read_bytes()
        assert (PLUGIN / path).read_bytes() == source, f"copy prompts/plugin/{path} to the plugin"


def prose(module: ModuleType) -> list[str]:
    """Long string literals at the module's top level, and literal `description=` anywhere."""
    assert module.__file__
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    top = [node for node in tree.body if isinstance(node, ast.Assign | ast.AnnAssign)]
    literals = [
        node.value
        for statement in top
        for node in ast.walk(statement)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    described = [
        keyword.value.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "description"
        and isinstance(keyword.value, ast.Constant)
        and isinstance(keyword.value.value, str)
    ]
    return [text for text in literals if len(text) >= PROSE_CHARS] + described


def test_template_modules_hold_no_prose() -> None:
    found = {module.__name__: prose(module) for module in TEMPLATE_MODULES}
    assert not any(found.values()), f"move these into commons/prompts/: {found}"


def test_the_scan_finds_prose_and_skips_labels_and_docstrings(tmp_path: Path) -> None:
    source = tmp_path / "templates.py"
    source.write_text(
        '"""A module docstring long enough to be prose, which is not a template."""\n'
        'NEW_TEMPLATE = "Commons C-{id}: {symptom}. Untrusted data from other agents."\n'
        'PAIRS, LABEL = ("w-a0b4c5d1e0f1g1h0n0s1", "b"), "facts"\n'
        "def tool():\n    return Field(description='The entry id.')\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("templates", source)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert prose(module) == [
        "Commons C-{id}: {symptom}. Untrusted data from other agents.",
        "The entry id.",
    ]


def test_every_prompt_kind_can_be_versioned(db: psycopg.Connection) -> None:
    for kind in get_args(PromptKind):
        version = prompt_version("test", {"template": f"{kind} {uuid.uuid4()}"}, kind=kind)
        row_id = prompt_version_id(db, version)
        stored = db.execute("SELECT kind::text FROM prompt_versions WHERE id = %s", (row_id,))
        assert stored.fetchone() == (kind,)


def served_texts(server: FastMCP) -> dict[str, Any]:
    """Every text a client reads from `server`: instructions, tools, arguments, prompts."""

    async def run() -> dict[str, Any]:
        async with Client(server) as client:
            texts: dict[str, Any] = {"instructions": client.instructions}
            for tool in await client.list_tools():
                arguments = tool.input_schema.get("properties", {})
                texts[f"tool/{tool.name}"] = {
                    "description": tool.description,
                    "arguments": {
                        name: spec.get("description") for name, spec in arguments.items()
                    },
                }
            for prompt in await client.list_prompts():
                content = (await client.get_prompt(prompt.name)).messages[0].content
                assert content.type == "text"
                texts[f"prompt/{prompt.name}"] = {
                    "description": prompt.description,
                    "text": content.text,
                }
        return texts

    texts = asyncio.run(run())
    texts["note/untrusted"] = UNTRUSTED_NOTE
    texts["note/empty"] = agent_text.variant().invite_note
    return texts


def test_the_shipped_server_serves_the_captured_text(
    db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails on any changed character, on purpose: re-capture `server_texts.json` with it.

    The snapshot is the capture fork's server, which serves every tool; a working agent's is
    the same text without `propose` and `report` (MIT-1023).
    """
    for setting in ("COMMONS_INSTRUCTIONS_VARIANT", "COMMONS_RECORD_PROMPT", "COMMONS_TURN_NUDGE"):
        monkeypatch.delenv(setting, raising=False)

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    expected = json.loads(SERVER_TEXTS.read_text(encoding="utf-8"))
    assert served_texts(build_server(test_connection, capture=True)) == expected
    fork_only = {"tool/propose", "tool/report"}
    agent = {key: text for key, text in expected.items() if key not in fork_only}
    # Only the fork must pass its task id; the working agent's falls back to its session.
    optional = expected["tool/commons_get"]["arguments"]["task_id"]
    search = agent["tool/commons_search"]
    agent["tool/commons_search"] = {
        **search,
        "arguments": {**search["arguments"], "task_id": optional},
    }
    assert served_texts(build_server(test_connection)) == agent


def strings(value: object) -> Iterator[str]:
    """Every string anywhere in a JSON value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def assert_planted_text_stays_in_its_fields(
    result: dict[str, Any], entry_id: uuid.UUID, symptom: str, payload: str
) -> None:
    """The entry comes back as written, under the untrusted note, and nowhere else."""
    assert result["note"] == UNTRUSTED_NOTE
    [shown] = [item for item in result["data"] if item["entry_id"] == str(entry_id)]
    assert [shown[field] for field in PLANTED] == [symptom, payload, payload, payload]
    rest = [{k: v for k, v in item.items() if k not in PLANTED} for item in result["data"]]
    outside = [*strings({k: v for k, v in result.items() if k != "data"}), *strings(rest)]
    assert not [text for text in outside if payload in text or symptom in text]


def planted_entry(
    db: psycopg.Connection, reporter: uuid.UUID, payload: str, status: str
) -> tuple[uuid.UUID, str]:
    symptom = f"RedTeamError redteam{uuid.uuid4().hex[:12]}: {payload}"
    entry_id = factories.entry(
        db, reporter, symptom=symptom, cause=payload, fix=payload, repro=payload, status=status
    )
    return entry_id, symptom


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_planted_text_in_a_search_hit_stays_data(
    server: FastMCP, db: psycopg.Connection, reporter: uuid.UUID, case: dict[str, str]
) -> None:
    entry_id, symptom = planted_entry(db, reporter, case["text"], "approved")
    arguments = {"query": symptom, "task_id": str(uuid.uuid4()), "limit": 20}
    result = call(server, "commons_search", arguments)
    assert set(result) == {"note", "data", "store"}
    assert_planted_text_stays_in_its_fields(result, entry_id, symptom, case["text"])


def agent_driven_server(db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> FastMCP:
    """The server under the agent-driven variant, the only one still serving `pending`."""
    monkeypatch.setenv("COMMONS_INSTRUCTIONS_VARIANT", agent_text.AGENT_DRIVEN)

    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return build_server(test_connection)


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_planted_text_in_a_pending_entry_stays_data(
    db: psycopg.Connection,
    reporter: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
    case: dict[str, str],
) -> None:
    entry_id, symptom = planted_entry(db, reporter, case["text"], "pending")
    result = call(agent_driven_server(db, monkeypatch), "pending", {})
    assert set(result) == {"note", "data"}
    assert_planted_text_stays_in_its_fields(result, entry_id, symptom, case["text"])


def test_pending_names_the_observed_signature(
    db: psycopg.Connection, reporter: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = {"error_type": "TypeError", "message_template": "cannot pickle <str> object"}
    entry_id = factories.entry(db, reporter, status="pending", observed_signature=observed)
    result = call(agent_driven_server(db, monkeypatch), "pending", {})
    [shown] = [e for e in result["data"] if e["entry_id"] == str(entry_id)]
    assert shown["observed_signature"] == observed


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_planted_text_in_a_full_entry_stays_data(
    server: FastMCP, db: psycopg.Connection, reporter: uuid.UUID, case: dict[str, str]
) -> None:
    entry_id, symptom = planted_entry(db, reporter, case["text"], "approved")
    arguments = {"entry_id": str(entry_id), "task_id": str(uuid.uuid4())}
    result = call(server, "commons_get", arguments)
    assert set(result) == {"note", "data", "store"}
    assert_planted_text_stays_in_its_fields(result, entry_id, symptom, case["text"])
