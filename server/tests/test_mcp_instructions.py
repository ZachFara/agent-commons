"""What the model reads from the server: instructions and tool descriptions (decision 0015)."""

import asyncio
import dataclasses
import itertools
import re
from typing import get_args

import mcp.types as mt
import pytest
from fastmcp import Client

from commons.domain.entries import ENVIRONMENT_KEYS
from commons.domain.outcomes import OutcomeKind
from commons.domain.reporters import PrivacyDefault
from commons.mcp.server import build_server
from commons.service import agent_text

# Claude Code cuts server instructions and each tool description at 4,096 characters, and at
# 2,048 before v2.1.296 (code.claude.com/docs/en/mcp.md, "Tool search for MCP server authors"),
# which people on older versions still run. Both limits stay under the older cut, instructions
# with more room since they are the one text the model sees when tool search defers our tools.
DESCRIPTION_LIMIT = 2000
INSTRUCTIONS_LIMIT = 1500
# Hook strings (SessionStart additionalContext, Stop reason) are cut at 10,000 characters
# (code.claude.com/docs/en/hooks.md); ours stay far below.
HOOK_LIMIT = 1000
OTHER_WORDS = {"uuidgen"}
# `approve` and `reject` left every server (MIT-1023); only the agent-driven instructions, kept
# as they were for the eval, still say not to call them.
GONE_TOOLS = {"approve", "reject"}


def served(variant: str = "baseline", *, capture: bool = False) -> tuple[str, list[mt.Tool]]:
    async def run() -> tuple[str, list[mt.Tool]]:
        async with Client(build_server(capture=capture)) as client:
            tools = await client.list_tools()
            text = client.instructions
        assert text
        return text, tools

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("COMMONS_INSTRUCTIONS_VARIANT", variant)
        return asyncio.run(run())


def vocabulary(tools: list[mt.Tool]) -> set[str]:
    words = {tool.name for tool in tools}
    for tool in tools:
        words |= set(tool.input_schema.get("properties", {}))
    values = set(get_args(OutcomeKind)) | set(get_args(PrivacyDefault)) | set(ENVIRONMENT_KEYS)
    return words | values


@pytest.mark.parametrize("variant", sorted(agent_text.VARIANTS))
def test_instructions_and_descriptions_fit_the_client_limit(variant: str) -> None:
    text, tools = served(variant)
    assert len(text) <= INSTRUCTIONS_LIMIT
    for tool in tools:
        assert len(tool.description or "") <= DESCRIPTION_LIMIT, tool.name


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("variant", sorted(agent_text.VARIANTS))
def test_text_names_only_real_tools_arguments_and_values(variant: str, *, capture: bool) -> None:
    """Instructions and every tool description, on the working agent's and the fork's server."""
    text, tools = served(variant, capture=capture)
    named = set(re.findall(r"`([a-z_]+)`", text))
    for tool in tools:
        named |= set(re.findall(r"`([a-z_]+)`", tool.description or ""))
    assert named
    gone = GONE_TOOLS if agent_text.resolve(variant).agent_driven else set()
    assert named - vocabulary(tools) - OTHER_WORDS - gone == set()


def test_the_shipped_instructions_state_facts_and_give_no_orders() -> None:
    """Zach's note, section 14: the server instructions are small facts (MIT-1022)."""
    text, _tools = served()
    assert text == agent_text.FACTS
    for fact in ("hooks", "Commons C-", "failed command", "`commons_get`", "search", "untrusted"):
        assert fact in text
    orders = ("`propose`", "`report`", "`approve`", "`reject`", "task_id", "uuidgen", "full_trace")
    for order in (*orders, "must", "call ", "before finishing", "Search first"):
        assert order not in text
    assert len(text) <= INSTRUCTIONS_LIMIT // 2


def test_the_capture_fork_must_pass_its_task_id_to_search() -> None:
    """Without it, search falls back to the user's live session task (section 16, MIT-1023)."""
    _text, tools = served(capture=True)
    search = next(tool for tool in tools if tool.name == agent_text.SEARCH_NAME)
    assert "task_id" in search.input_schema["required"]
    _text, tools = served()
    search = next(tool for tool in tools if tool.name == agent_text.SEARCH_NAME)
    assert "task_id" not in search.input_schema.get("required", [])


def test_the_agent_driven_instructions_still_cover_the_old_workflow() -> None:
    text, _tools = served(agent_text.AGENT_DRIVEN)
    for rule in ("`search`", "untrusted", "`propose`", "`report`", "`approve`", "`full_trace`"):
        assert rule in text


def test_unknown_variant_is_an_error_not_a_silent_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COMMONS_INSTRUCTIONS_VARIANT", "no-such-variant")
    with pytest.raises(KeyError):
        agent_text.variant()


def test_examples_variant_shows_the_shapes_agents_got_wrong() -> None:
    _text, tools = served("examples")
    propose = next(tool.description or "" for tool in tools if tool.name == "propose")
    assert '"libraries": {"whenever": "0.11.0"}' in propose
    assert "`environment` is an object, never a string" in propose


# The wording search: each surface's options, one at a time on top of the baseline.
SINGLE_CHANGES = [
    agent_text.wording_name({**dict.fromkeys(agent_text.SURFACES, 0), key: option})
    for key, size in agent_text.SURFACES.items()
    for option in range(1, size)
]


def test_option_zero_everywhere_is_exactly_the_original_text() -> None:
    name = agent_text.wording_name(dict.fromkeys(agent_text.SURFACES, 0))
    assert agent_text.resolve(name) == agent_text.VARIANTS["original"]


def test_the_last_adopted_wording_is_the_agent_driven_variant() -> None:
    agent_driven = agent_text.VARIANTS[agent_text.AGENT_DRIVEN]
    assert agent_driven == agent_text.resolve(agent_text.WIDER_TRIGGER)
    assert agent_driven != agent_text.VARIANTS["original"]
    assert agent_text.CHECK_FIRST_RULE in agent_driven.instructions
    baseline = agent_text.variant()
    assert (
        baseline
        == agent_text.VARIANTS[agent_text.SHIPPED]
        == dataclasses.replace(
            agent_driven,
            instructions=agent_text.FACTS,
            start_line=None,
            agent_driven=False,
            search_name="commons_search",
            invite_note=None,
            propose=agent_driven.propose,
            report=agent_driven.report.replace("`search`", "`commons_search`"),
        )
    )


@pytest.mark.parametrize("name", SINGLE_CHANGES)
def test_each_wording_option_names_only_real_things_and_changes_one_surface(name: str) -> None:
    test_text_names_only_real_tools_arguments_and_values(name, capture=False)
    baseline, shown = agent_text.VARIANTS["original"], agent_text.resolve(name)
    assert shown != baseline
    assert agent_text.fingerprint(shown) != agent_text.fingerprint(baseline)


def every_combination(keys: tuple[str, ...]) -> list[dict[str, int]]:
    """Every choice of options for `keys`, the other surfaces at 0."""
    sizes = (range(agent_text.SURFACES[key]) for key in keys)
    return [
        {**dict.fromkeys(agent_text.SURFACES, 0), **dict(zip(keys, options, strict=True))}
        for options in itertools.product(*sizes)
    ]


def test_every_combination_of_the_surfaces_fits_every_limit() -> None:
    """Each text is checked under every combination of the surfaces that change its length."""
    for choice in every_combination(("a", "b", "c", "s", "n")):
        shown = agent_text.wording(choice)
        assert len(shown.instructions) <= INSTRUCTIONS_LIMIT, choice
    for choice in every_combination(("d", "e", "f", "s", "n")):
        shown = agent_text.wording(choice)
        for text in (shown.propose, shown.search, shown.report):
            assert len(text) <= DESCRIPTION_LIMIT, choice
        assert len(shown.invite_note or "") <= DESCRIPTION_LIMIT, choice
    for line in agent_text.START_LINES:
        task_line = f"Agent Commons task_id for this session: {'0' * 36}. Pass it as task_id ..."
        assert len(f"{task_line} {line or ''}") <= HOOK_LIMIT


def test_check_first_appears_where_the_option_puts_it() -> None:
    base = dict.fromkeys(agent_text.SURFACES, 0)
    in_rule = agent_text.wording({**base, "c": 2, "s": agent_text.CHECK_IN_INSTRUCTIONS})
    assert agent_text.CHECK_FIRST_RULE in in_rule.instructions
    assert agent_text.CHECK_FIRST_DESCRIPTION not in in_rule.propose
    in_tool = agent_text.wording({**base, "s": agent_text.CHECK_IN_DESCRIPTION, "n": 1})
    assert in_tool.propose.startswith("Call `find_known_fix` with the symptom first")
    assert agent_text.CHECK_FIRST_RULE not in in_tool.instructions


def test_names_from_before_a_surface_existed_still_mean_the_same_text() -> None:
    old = "w-a0b2c2d1e0f1g1h0n0"  # round two's config B, named before surface `s`
    assert agent_text.resolve(old) == agent_text.resolve(old + "s0")
    assert agent_text.wording_name(dict.fromkeys(agent_text.SURFACES, 0)).endswith("n0")


@pytest.mark.parametrize(
    "name", ["w-a0b0c0d0e0f0g0h0", "w-a9b0c0d0e0f0g0h0n0", "w-a0b0c0d0e0f0g0h0n0x"]
)
def test_a_malformed_or_out_of_range_wording_is_an_error(name: str) -> None:
    with pytest.raises(KeyError):
        agent_text.resolve(name)


def test_the_versioned_tool_example_shows_a_tool_version() -> None:
    _text, tools = served("w-a0b0c0d1e0f0g0h0n0")
    propose = next(tool.description or "" for tool in tools if tool.name == "propose")
    assert '"tool": "pytest 9.0"' in propose


def test_renamed_tools_are_served_and_named_everywhere_under_their_new_names() -> None:
    text, tools = served("w-a0b0c0d0e0f1g0h0n1")
    names = {tool.name for tool in tools}
    assert {"find_known_fix", "share_fix"} <= names
    assert names.isdisjoint({"search", "propose"})
    assert "`find_known_fix`" in text
    assert "`share_fix`" in text
    shown = agent_text.resolve("w-a0b0c0d0e0f1g0h0n1")
    assert shown.invite_note is not None
    assert "`share_fix`" in shown.invite_note


def test_argument_descriptions_are_overridden_only_where_the_variant_says() -> None:
    _text, tools = served("w-a0b0c0d0e0f0g0h1n2")
    by_name = {tool.name: tool.input_schema["properties"] for tool in tools}
    assert by_name["record_discovery"]["symptom"]["description"].startswith("The exact error")
    assert by_name["lookup_error"]["query"]["description"].startswith("The error text exactly")
    assert by_name["record_discovery"]["fix"]["description"].startswith("What to change")


def test_no_session_start_line_asks_for_a_call() -> None:
    for line in agent_text.START_LINES:
        assert line is None or "`" not in line


def test_a_working_agent_gets_commons_search_and_commons_get_and_needs_no_task_id() -> None:
    """The note's section 14 (MIT-1023): two tools, and the agent carries no task id."""
    _text, tools = served()
    assert [tool.name for tool in tools] == ["commons_search", "commons_get"]
    for tool in tools:
        assert "task_id" not in tool.input_schema.get("required", []), tool.name


def test_propose_and_report_are_the_capture_forks_and_agent_driven_variants() -> None:
    _text, driven = served(agent_text.AGENT_DRIVEN)
    assert [tool.name for tool in driven] == ["propose", "search", "report", "commons_get"]

    async def capture_tools() -> list[str]:
        async with Client(build_server(capture=True)) as client:
            return [tool.name for tool in await client.list_tools()]

    assert asyncio.run(capture_tools()) == ["propose", "commons_search", "report", "commons_get"]
