"""Every place an LLM reads our text is registered, snapshotted and red-teamed (MIT-967).

`docs/text-surfaces.md` is the registry: its table rows name each template as `module.NAME`.
"""

import ast
import asyncio
import importlib.util
import json
import re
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
from commons.domain.prompts import PromptKind, prompt_version
from commons.mcp import server as mcp_server
from commons.mcp.server import UNTRUSTED_NOTE, build_server
from commons.service import agent_text
from commons.store.connection import Connection
from commons.store.prompt_versions import prompt_version_id
from mcp_client import call

TESTS = Path(__file__).parent
INVENTORY = TESTS.parents[1] / "docs" / "text-surfaces.md"
SERVER_TEXTS = TESTS / "server_texts.json"
CASES: list[dict[str, str]] = json.loads(
    (TESTS / "injection_cases.json").read_text(encoding="utf-8")
)
# Modules whose module-level strings are text an LLM reads, by the prefix the inventory uses.
# A module that holds new templates joins this map and gets its rows in the inventory.
TEMPLATE_MODULES: dict[str, ModuleType] = {"agent_text": agent_text, "mcp.server": mcp_server}
# The entry fields a contributor writes and every response shows.
PLANTED = ("symptom", "cause", "fix", "repro")


def holds_text(value: object) -> bool:
    """A string, or a tuple, list or dict whose values hold one."""
    if isinstance(value, str):
        return True
    if isinstance(value, dict):
        return any(map(holds_text, value.values()))
    if isinstance(value, tuple | list):
        return any(map(holds_text, value))
    return False


def module_texts(module: ModuleType) -> set[str]:
    """Names the module assigns at its top level (not imports) whose value holds text."""
    assert module.__file__
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    targets = [
        target
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
    ]
    names = {
        name.id for target in targets for name in ast.walk(target) if isinstance(name, ast.Name)
    }
    return {name for name in names if holds_text(getattr(module, name))}


def registered() -> set[tuple[str, str]]:
    """Every `module.NAME` the inventory's table rows name."""
    prefixes = "|".join(map(re.escape, TEMPLATE_MODULES))
    pattern = re.compile(rf"`({prefixes})\.(\w+)`")
    rows = [line for line in INVENTORY.read_text(encoding="utf-8").splitlines() if line[:1] == "|"]
    return {(match[1], match[2]) for line in rows for match in pattern.finditer(line)}


def test_every_template_string_is_a_registered_surface() -> None:
    defined = {
        (key, name) for key, module in TEMPLATE_MODULES.items() for name in module_texts(module)
    }
    missing = sorted(f"{key}.{name}" for key, name in defined - registered())
    assert not missing, f"add these to a table in docs/text-surfaces.md: {missing}"


def test_every_registered_surface_still_exists() -> None:
    stale = sorted(
        f"{key}.{name}" for key, name in registered() if not hasattr(TEMPLATE_MODULES[key], name)
    )
    assert not stale, f"docs/text-surfaces.md names constants that are gone: {stale}"


def test_the_scan_finds_new_templates_and_skips_imports_and_numbers(tmp_path: Path) -> None:
    source = tmp_path / "templates.py"
    source.write_text(
        "from commons.service.agent_text import INSTRUCTIONS\n"
        'NEW_TEMPLATE = "Commons C-{id}: {symptom}"\n'
        'PAIRS, LIMIT = ("a", "b"), 3\n'
        "WEIGHTS = {'a': 1}\n"
        "for _loop in ('x',):\n    pass\n",
        encoding="utf-8",
    )
    spec = importlib.util.spec_from_file_location("templates", source)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module_texts(module) == {"NEW_TEMPLATE", "PAIRS"}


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


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_planted_text_in_a_full_entry_stays_data(
    server: FastMCP, db: psycopg.Connection, reporter: uuid.UUID, case: dict[str, str]
) -> None:
    entry_id, symptom = planted_entry(db, reporter, case["text"], "approved")
    arguments = {"entry_id": str(entry_id), "task_id": str(uuid.uuid4())}
    result = call(server, "commons_get", arguments)
    assert set(result) == {"note", "data", "store"}
    assert_planted_text_stays_in_its_fields(result, entry_id, symptom, case["text"])
