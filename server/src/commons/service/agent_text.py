"""Text the agent reads from us: server instructions, tool descriptions, hook messages.

Lives in `service` because both entrypoints (the MCP server and the hook CLI) consume it.

Claude Code silently truncates each at about 2,048 characters (and server instructions may share
a budget across servers), so tests keep them well under that. Cross-cutting rules live in
INSTRUCTIONS; how to use one tool lives in that tool's description (decision 0015).

Variants (decision 0023, T35): each experiment on what the agent sees is a named variant,
selected with COMMONS_INSTRUCTIONS_VARIANT. "baseline" is what ships. Until MIT-1022 a variant
was adopted into the baseline only after it measurably helped on hold-out scenarios; MIT-1022
replaced the agent-driven text (orders to search, propose and report) with FACTS, as Zach's note
asks ("Agents never have to remember Commons exists"), and kept it as the "agent-driven" variant.

The texts live in `commons/prompts/` (MIT-1028), each a row in docs/text-surfaces.md;
`test_text_surfaces.py` fails on one that isn't (MIT-967), and on prose written here instead.
"""

import hashlib
import os
import re
from dataclasses import dataclass, fields, replace
from functools import cache

from commons.domain.prompts import PromptVersion, prompt_file, prompt_version

# The texts themselves live in `commons/prompts/` (the note's section 15, MIT-1028); this module
# names them and builds the variants.
_SERVER, _HOOKS, _INJECTION = prompt_file("server"), prompt_file("hooks"), prompt_file("injection")
_FALLBACK, _CAPTURE = prompt_file("fallback"), prompt_file("capture")

INSTRUCTIONS = _SERVER.text("instructions")

# What ships since MIT-1022 (Zach's note, sections 3 and 14): short facts, no orders. The hooks
# push matching entries, so the agent never has to remember Commons; it may look things up.
FACTS = _SERVER.text("facts")

PROPOSE = _SERVER.text("propose")

SEARCH = _SERVER.text("search")

REPORT = _SERVER.text("report")

# Variant "examples": the same rules, with the argument shapes agents guess wrong shown as a
# complete worked example (eval transcripts: `environment` passed as a string, `libraries` as a
# list, invented `title`/`body` fields; 3-5 failed calls before one was accepted).
PROPOSE_EXAMPLES = _SERVER.text("propose_examples")

SEARCH_EXAMPLES = _SERVER.text("search_examples")


# Variant "rule": the propose rule keyed on the cause, not the effort. Every verified hard
# scenario was diagnosed on first read and then skipped with "it was a one-attempt fix": the
# baseline rule's "more than one attempt" excludes exactly the discoveries worth sharing.
_BASELINE_PROPOSE_RULE = INSTRUCTIONS[
    INSTRUCTIONS.index("Propose on surprise:") : INSTRUCTIONS.index("own logic.")
    + len("own logic.")
]
_RULE_PROPOSE_RULE = _SERVER.text("rule_propose_rule")
INSTRUCTIONS_RULE = INSTRUCTIONS.replace(_BASELINE_PROPOSE_RULE, _RULE_PROPOSE_RULE)
if INSTRUCTIONS_RULE == INSTRUCTIONS:
    msg = "INSTRUCTIONS_RULE replacement did not match the baseline propose rule"
    raise ValueError(msg)

# Variant "start": the SessionStart hook's injected context asks for a search before the first fix.
START_LINE = _HOOKS.text("start_line")

# Variant "invite": an empty search result points at `propose`, where the agent is already
# looking, instead of returning a bare empty list.
INVITE_NOTE = _SERVER.text("invite_note")

# Variant "nudge": the Stop hook, when the session fixed failing tests without ever searching,
# blocks once and names the signal it observed.
NUDGE = _HOOKS.text("nudge")

# The hooks' own text (MIT-609) in the agent-driven variants (`Variant.agent_driven`); the
# baseline shows neither since MIT-1022. The installed hook client renders these, so they are
# templates: the hook version hashes them before the task id and entry ids are filled in.
SESSION_START = _HOOKS.text("session_start")
REPORT_REMINDER = _HOOKS.text("report_reminder")
# Every (SessionStart, report reminder) pair a released client has shown, the current one
# last. When either changes, keep the old texts in prompts/hooks.toml under new keys and list
# their pair here first, so a hosted server still names the hook versions older clients send.
RELEASED_HOOK_TEXTS = ((SESSION_START, REPORT_REMINDER),)


# Per-turn nudge (decision 0034): sent by the store, not the hooks, so one server setting
# (COMMONS_TURN_NUDGE=on) turns it on or off for everyone without upgrading installed hooks.
# Off until an eval shows it helps; the agent may decline.
TURN_NUDGE = _SERVER.text("turn_nudge")
# The same nudge on a signal that needs no tests (MIT-652; `domain/retries.py` defines it): a
# command that failed and later worked, a CI check retried until it passed, or a test fixed.
# An eval condition only (COMMONS_TURN_NUDGE=commands), off by default; nothing ships it.
COMMAND_NUDGE = _SERVER.text("command_nudge")
# COMMONS_TURN_NUDGE's settings that turn a nudge on, with its text and its version label.
TURN_NUDGES = {"on": (TURN_NUDGE, "turn-nudge"), "commands": (COMMAND_NUDGE, "command-nudge")}


def turn_nudge_setting() -> str:
    """Return COMMONS_TURN_NUDGE, normalized: `off` (the default), `on` or `commands`."""
    return os.environ.get("COMMONS_TURN_NUDGE", "off").strip().lower()


# `/commons:record` (decision 0034): an MCP prompt, which clients show as a slash command. It
# costs nothing unless invoked. On unless COMMONS_RECORD_PROMPT=off (the owner, 2026-11-08).
RECORD_PROMPT = _SERVER.text("record_prompt")


# The opt-in CLAUDE.md line (MIT-954): `commons install-hooks --claude-md` adds it between the
# markers, never by default. Always in context once added, so one factual sentence.
CLAUDE_MD_LINE = _SERVER.text("claude_md_line")
CLAUDE_MD_MARKERS = ("<!-- agent-commons:start -->", "<!-- agent-commons:end -->")


@dataclass(frozen=True)
class Variant:
    """What one experiment shows the agent. Surfaces not listed are unchanged."""

    instructions: str
    propose: str
    search: str
    report: str
    start_line: str | None = None  # appended to the SessionStart context
    invite_note: str | None = None  # replaces the note on an empty search result
    nudge: str | None = None  # Stop-hook block message when tests were fixed without a search
    search_name: str = "search"
    propose_name: str = "propose"
    arguments: tuple[tuple[str, str, str], ...] = ()  # (tool, argument, description) overrides
    tools: bool = True  # False: hooks without the MCP server, so no hook text asks for a call
    # True: the design before MIT-1022. SessionStart shows the task id line, Stop blocks with
    # the report reminder. False: SessionStart shows only pushes, Stop only notes (never blocks).
    agent_driven: bool = True


VARIANTS: dict[str, Variant] = {
    # The text that shipped until the wording search; "baseline" (what ships now) is set below.
    "original": Variant(INSTRUCTIONS, PROPOSE, SEARCH, REPORT),
    "examples": Variant(INSTRUCTIONS, PROPOSE_EXAMPLES, SEARCH_EXAMPLES, REPORT),
    "rule": Variant(INSTRUCTIONS_RULE, PROPOSE, SEARCH, REPORT),
    "start": Variant(INSTRUCTIONS, PROPOSE, SEARCH, REPORT, start_line=START_LINE),
    "invite": Variant(INSTRUCTIONS, PROPOSE, SEARCH, REPORT, invite_note=INVITE_NOTE),
    "nudge": Variant(INSTRUCTIONS, PROPOSE, SEARCH, REPORT, nudge=NUDGE),
    # Second round (decision 0023): `start` opened the search gate and nothing opened the propose
    # gate, so the surfaces that act after an empty search are combined on top of it.
    "start-invite": Variant(
        INSTRUCTIONS, PROPOSE, SEARCH, REPORT, start_line=START_LINE, invite_note=INVITE_NOTE
    ),
    "start-rule": Variant(INSTRUCTIONS_RULE, PROPOSE, SEARCH, REPORT, start_line=START_LINE),
    "start-all": Variant(
        INSTRUCTIONS_RULE,
        PROPOSE_EXAMPLES,
        SEARCH_EXAMPLES,
        REPORT,
        start_line=START_LINE,
        invite_note=INVITE_NOTE,
    ),
}


# Wording search (decision 0023, T35): no forced prompts, only the text the agent reads. Each
# surface has alternatives and option 0 is the baseline, so `w-a0b0c0d0e0f0` is what ships.
# Instructions stay under the client's limit with any combination (tests check all of them).


def _paragraph(start: str, end: str) -> str:
    """Return the baseline instructions paragraph from `start` through `end`."""
    return INSTRUCTIONS[INSTRUCTIONS.index(start) : INSTRUCTIONS.index(end) + len(end)]


_BASELINE_FRAMING = _paragraph("Agent Commons:", "actually helped.")
_BASELINE_SEARCH_RULE = _paragraph("Search first:", "same problem.")

FRAMINGS = (_BASELINE_FRAMING, *_SERVER.texts("framings"))
SEARCH_RULES = (_BASELINE_SEARCH_RULE, *_SERVER.texts("search_rules"))
PROPOSE_RULES = (_BASELINE_PROPOSE_RULE, *_SERVER.texts("propose_rules"))

# The worked example with `tool` versioned: round two's most common rejection was an
# unversioned `"tool": "pytest"`, which the `examples` text never shows.
PROPOSE_EXAMPLES_TOOL = _SERVER.text("propose_examples_tool")

PROPOSE_VALUE = _SERVER.text("propose_value")

SEARCH_TRIGGER = _SERVER.text("search_trigger")

PROPOSE_DESCRIPTIONS = (PROPOSE, PROPOSE_EXAMPLES_TOOL, PROPOSE_VALUE)
SEARCH_DESCRIPTIONS = (SEARCH, SEARCH_TRIGGER)
EMPTY_NOTES = (None, INVITE_NOTE)  # the note on an empty search result; None keeps the default

# One framing sentence in the SessionStart context. It never asks for a call: `start` showed a
# forced search runs on every session, typos included, which nobody would want installed.
START_LINES = (None, *_HOOKS.texts("start_lines"))

# Argument descriptions: (tool, argument, description). The defaults live in mcp/server.py.
ARGUMENTS: tuple[tuple[tuple[str, str, str], ...], ...] = tuple(
    tuple(
        (tool, argument, text) for key, text in option.items() for tool, argument in [key.split()]
    )
    for option in _SERVER.tables("argument_options")
)

# The note's names for the two tools a working agent gets (section 14, MIT-1023).
SEARCH_NAME, GET_NAME = _SERVER.text("search_name"), _SERVER.text("get_name")
# Tool names (search, propose). The agent sees the name in its tool list on every turn.
NAMES = tuple((names["search"], names["propose"]) for names in _SERVER.tables("names"))

# Check before proposing (round three). Opus rarely searched and re-proposed fixes the store
# already had (10 of 12 sessions in the two known-entry scenarios); this asks for a search only
# at the moment of proposing. Option 1 lives in the instructions, which stay visible when Claude
# Code defers tool descriptions behind tool search; option 2 leads the `propose` description.
CHECK_FIRST_RULE = _SERVER.text("check_first_rule")
CHECK_FIRST_DESCRIPTION = _SERVER.text("check_first_description")
CHECK_IN_INSTRUCTIONS, CHECK_IN_DESCRIPTION = 1, 2
CHECKS = (0, CHECK_IN_INSTRUCTIONS, CHECK_IN_DESCRIPTION)  # 0: no check

SURFACES: dict[str, int] = {
    "a": len(FRAMINGS),
    "b": len(SEARCH_RULES),
    "c": len(PROPOSE_RULES),
    "d": len(PROPOSE_DESCRIPTIONS),
    "e": len(SEARCH_DESCRIPTIONS),
    "f": len(EMPTY_NOTES),
    "g": len(START_LINES),
    "h": len(ARGUMENTS),
    "n": len(NAMES),
    "s": len(CHECKS),
}
# Surfaces added after round two are optional in a name and default to 0, so every name used
# before them still resolves to the same text, and one text has one name.
OPTIONAL_SURFACES = ("s",)
_WORDING = re.compile(
    "w-"
    + "".join(rf"(?:{key}(\d))?" if key in OPTIONAL_SURFACES else rf"{key}(\d)" for key in SURFACES)
)


def _swap(text: str, old: str, new: str) -> str:
    if old == new:
        return text
    swapped = text.replace(old, new)
    if swapped == text:
        msg = f"baseline text not found: {old[:40]!r}"
        raise ValueError(msg)
    return swapped


def wording_name(choice: dict[str, int]) -> str:
    """Return the variant name for one option per surface, e.g. `w-a0b2c1d0e1f0`."""
    return "w-" + "".join(
        f"{key}{choice[key]}"
        for key in SURFACES
        if key not in OPTIONAL_SURFACES or choice.get(key, 0)
    )


def wording(choice: dict[str, int]) -> Variant:
    """Build the variant that shows option `choice[key]` of every surface."""
    instructions = INSTRUCTIONS
    for options, baseline, key in (
        (FRAMINGS, _BASELINE_FRAMING, "a"),
        (SEARCH_RULES, _BASELINE_SEARCH_RULE, "b"),
        (PROPOSE_RULES, _BASELINE_PROPOSE_RULE, "c"),
    ):
        instructions = _swap(instructions, baseline, options[choice[key]])
    propose = PROPOSE_DESCRIPTIONS[choice["d"]]
    check = choice.get("s", 0)
    if check == CHECK_IN_INSTRUCTIONS:
        rule = PROPOSE_RULES[choice["c"]]
        instructions = _swap(instructions, rule, f"{rule} {CHECK_FIRST_RULE}")
    elif check == CHECK_IN_DESCRIPTION:
        propose = f"{CHECK_FIRST_DESCRIPTION}\n\n{propose}"
    search_name, propose_name = NAMES[choice["n"]]

    def named(text: str) -> str:
        return text.replace("`search`", f"`{search_name}`").replace(
            "`propose`", f"`{propose_name}`"
        )

    note = EMPTY_NOTES[choice["f"]]
    return Variant(
        named(instructions),
        named(propose),
        named(SEARCH_DESCRIPTIONS[choice["e"]]),
        named(REPORT),
        start_line=START_LINES[choice["g"]],
        invite_note=None if note is None else named(note),
        search_name=search_name,
        propose_name=propose_name,
        arguments=ARGUMENTS[choice["h"]],
    )


def resolve(name: str) -> Variant:
    """Return a named variant or a wording-search variant; unknown names raise KeyError."""
    if name in VARIANTS:
        return VARIANTS[name]
    match = _WORDING.fullmatch(name)
    if match is None:
        raise KeyError(name)
    digits = (0 if digit is None else int(digit) for digit in match.groups())
    choice = dict(zip(SURFACES, digits, strict=True))
    if any(choice[key] >= size for key, size in SURFACES.items()):
        raise KeyError(name)
    return wording(choice)


# Adopted 2026-10-25 (decision 0023, cross-model confirmation): a direct search rule, the
# hindsight propose rule narrowed to behavior "its docs don't state", a search-before-propose
# check in the instructions, the worked example with a versioned `tool`, an invitation on an
# empty search, and the "connected" session-start line. On 13 scenarios no round was tuned on,
# good proposals rose from 18/27 to 25/27 on Opus 5.5 and from 2/27 to 18/27 on Sonnet, with no
# proposal and no search on any control and every bug still fixed.
PREVIOUS_SHIPPED = "w-a0b4c5d1e0f1g1h0n0s1"
AGENT_DRIVEN = "agent-driven"
VARIANTS["previous"] = resolve(PREVIOUS_SHIPPED)
# Adopted 2026-10-31 (decision 0034): the propose rule widened to surprising defaults and bare
# error pages. On the two multi-turn scenarios Sonnet filed both proposals in 6 of 6 sessions
# (4 of 6 with the previous text) and Opus in 6 of 6 either way, with no proposal on any of
# the 12 control sessions in either condition.
WIDER_TRIGGER = PREVIOUS_SHIPPED.replace("c5", f"c{len(PROPOSE_RULES) - 1}")
# The last wording that shipped: "baseline" until MIT-1022, reproducible as "agent-driven".
VARIANTS[AGENT_DRIVEN] = resolve(WIDER_TRIGGER)
# Shipped since MIT-1022 (Zach's note, section 14): instructions are FACTS, SessionStart shows
# only the dependency index (or nothing), Stop never blocks. Since MIT-1023 its server serves
# `commons_search` and `commons_get` only (`tool_names`), and an empty search invites nothing.
# "facts" is its stable name, so eval results keep meaning this text when "baseline" moves on.
SHIPPED = "facts"
_DRIVEN = VARIANTS[AGENT_DRIVEN]
VARIANTS[SHIPPED] = replace(
    _DRIVEN,
    instructions=FACTS,
    # The capture fork's descriptions name the search tool its server serves.
    propose=_DRIVEN.propose.replace("`search`", f"`{SEARCH_NAME}`"),
    report=_DRIVEN.report.replace("`search`", f"`{SEARCH_NAME}`"),
    start_line=None,
    agent_driven=False,
    search_name=SEARCH_NAME,
    invite_note=None,  # it asks for `propose`, which a working agent no longer has (MIT-1023)
)
VARIANTS["baseline"] = VARIANTS[SHIPPED]


# Drafts from the review of where the owner had to ask agents about the commons (MIT-595,
# MIT-625). Not shipped: each is one change on top of the agent-driven text, for the eval.
# The misses were config work with no failing test (an app overwriting its settings, a default
# winning), and 3 of 4 real `propose` calls were rejected for an unversioned `tool`, which the
# shipped worked example (a pytest run) did not prevent. Instructions have little room left
# under the limit (the shipped text uses 1,318 of 1,500), so the lines are short.
_SHIPPED_SEARCH_RULE = SEARCH_RULES[4]
# The search rule widened the way the propose rule was (decision 0034 step 6), and told what to
# search with when there is no error text.
SEARCH_RULE_SURPRISE = _SERVER.text("search_rule_surprise")
# An agent whose first fix undid its own mistake (say, an edit the app then overwrote) files
# the whole thing as its own error and skips the surprise behind it.
OWN_MISTAKE_LINE = _SERVER.text("own_mistake_line")
# Agents wrote what they learned into AGENTS.md or memory and stopped there.
LESSON_ALSO_PROPOSE_LINE = _SERVER.text("lesson_also_propose_line")
# The shipped worked example, plus one for a tool with no error text: `tool` names it with its
# version, the shape the rejected calls got wrong. The example's mechanism (cron's `%`) and its
# words are checked against every eval scenario's cause, so it gives none of them away.
APP_EXAMPLE = _SERVER.text("app_example")
PROPOSE_EXAMPLES_APP = VARIANTS[AGENT_DRIVEN].propose + APP_EXAMPLE
_DRAFT_EDITS = {
    "search-surprise": (_SHIPPED_SEARCH_RULE, SEARCH_RULE_SURPRISE),
    "own-mistake": ("even for a one-line fix.", f"even for a one-line fix. {OWN_MISTAKE_LINE}"),
    "lesson-also-propose": (CHECK_FIRST_RULE, f"{CHECK_FIRST_RULE} {LESSON_ALSO_PROPOSE_LINE}"),
}


def _draft(edits: list[tuple[str, str]], propose: str) -> Variant:
    """Return the agent-driven variant with `edits` made to its instructions and `propose`."""
    shipped = VARIANTS[AGENT_DRIVEN]
    instructions = shipped.instructions
    for old, new in edits:
        instructions = _swap(instructions, old, new)
    return replace(shipped, instructions=instructions, propose=propose)


for _name, _edit in _DRAFT_EDITS.items():
    VARIANTS[_name] = _draft([_edit], VARIANTS[AGENT_DRIVEN].propose)
VARIANTS["propose-example"] = _draft([], PROPOSE_EXAMPLES_APP)
VARIANTS["combined"] = _draft(list(_DRAFT_EDITS.values()), PROPOSE_EXAMPLES_APP)

# Store visibility (MIT-653), not shipped: in two real misses the agent used the wrong store,
# or wrote the lesson to AGENTS.md instead of the commons. The SessionStart context names the
# session's store after the shipped start line; the hook fills `{store}` with
# `identity.store_label` (a hosted server's host, or the local database's name, never a secret).
# Shipping it changes what installed hooks show, so its hook version joins RELEASED_HOOK_TEXTS
# only then.
STORE_LINE = _HOOKS.text("store_line")
_STORE_START_LINE = f"{VARIANTS[AGENT_DRIVEN].start_line} {STORE_LINE}"
VARIANTS["store-line"] = replace(VARIANTS[AGENT_DRIVEN], start_line=_STORE_START_LINE)
# The eval condition that pairs it with `lesson-also-propose`: both aim at the AGENTS.md miss.
VARIANTS["lesson-store"] = replace(VARIANTS["lesson-also-propose"], start_line=_STORE_START_LINE)

# The `hooks` eval arm (MIT-1019): the hooks without the commons MCP server, to measure what the
# pushes do without the ceremony of tools. Its agent has no commons tool, so SessionStart shows
# no task id line and no start line, Stop asks for nothing and points at nothing, and pushes
# render through the HOOKS_ONLY templates, which leave out `commons_get`.
HOOKS_ONLY = "hooks-only"
VARIANTS[HOOKS_ONLY] = replace(VARIANTS[AGENT_DRIVEN], start_line=None, tools=False)


def tool_names(shown: Variant, *, capture: bool = False) -> tuple[str, ...]:
    """Name the MCP tools served under `shown` (MIT-1023, the note's section 14).

    A working agent gets search and `commons_get` only: hooks push, the capture fork writes, so
    the fork's server adds `propose` and `report`. Agent-driven variants keep the full tool set
    from before the note, so their eval results stay reproducible.
    """
    if shown.agent_driven:
        old = ("approve", "reject", "pending", "status")
        return (shown.search_name, shown.propose_name, "report", *old, GET_NAME)
    tools = (shown.search_name, GET_NAME)
    return (*tools, shown.propose_name, "report") if capture else tools


def _variant_name() -> str:
    return os.environ.get("COMMONS_INSTRUCTIONS_VARIANT", "baseline")


def variant() -> Variant:
    """Return the variant named by COMMONS_INSTRUCTIONS_VARIANT, or the baseline."""
    return resolve(_variant_name())


def variant_label(*, turn_nudge: str, record: bool) -> str:
    """Name what the server serves, for its prompt version (decision MIT-566).

    The variant name, the variant `baseline` or the wording `agent-driven` or `previous` stands
    for, and the extras switched on: `baseline:facts+record`.
    `turn_nudge` is COMMONS_TURN_NUDGE's setting.
    """
    name = _variant_name()
    aliases = {"baseline": SHIPPED, AGENT_DRIVEN: WIDER_TRIGGER, "previous": PREVIOUS_SHIPPED}
    wording_of = aliases.get(name)
    label = name if wording_of is None else f"{name}:{wording_of}"
    nudge = TURN_NUDGES.get(turn_nudge)
    return label + (f"+{nudge[1]}" if nudge else "") + ("+record" if record else "")


def fingerprint(shown: Variant) -> str:
    """Return a short hash over every surface of a variant, so a changed word changes the id.

    Eval results carry this, so a number can always be traced to the exact text that produced it.
    """
    digest = hashlib.sha256()
    for field in fields(shown):
        # added later, so hashed only when off: older variants keep their fingerprints
        if field.name in {"tools", "agent_driven"} and getattr(shown, field.name):
            continue
        digest.update(field.name.encode())
        digest.update(b"\0")
        digest.update(str(getattr(shown, field.name) or "").encode())
        digest.update(b"\0")
    return digest.hexdigest()[:12]


# Hook versions (MIT-609): the text the installed hook client shows, which no server sees.
# The client hashes it and sends a hosted server only the first 12 characters, so the server
# names a hash from the hook texts this code has released, and stores any other as sent.
UNRECOGNIZED = "unrecognized"
# (shows the hook texts, start_line, nudge): what a variant's hooks show of their own
HookKey = tuple[bool, str | None, str | None]


def _hook_key(shown: Variant) -> HookKey:
    """Return what `shown` adds to the hooks; hooks-only and baseline add no task id line."""
    return (shown.tools and shown.agent_driven, shown.start_line, shown.nudge)


def _hook_surfaces(texts: tuple[str, str], key: HookKey) -> dict[str, str]:
    session_start, report_reminder = texts
    shows_texts, start_line, nudge = key
    surfaces = (
        {"session_start": session_start, "report_reminder": report_reminder} if shows_texts else {}
    )
    if start_line:
        surfaces["start_line"] = start_line
    if nudge:
        surfaces["nudge"] = nudge
    return surfaces


def _hook_labels() -> dict[HookKey, str]:
    """Name each start line and nudge by the named variants that show it, else its wording."""
    names: dict[HookKey, list[str]] = {}
    for name, shown in VARIANTS.items():
        names.setdefault(_hook_key(shown), []).append(name)
    for option, line in enumerate(START_LINES):  # wording variants never nudge
        names.setdefault((True, line, None), [f"wording g{option}"])
    return {key: ", ".join(found) for key, found in names.items()}


def hook_version(shown: Variant) -> PromptVersion:
    """Return the hook version a client running `shown` shows the agent."""
    key = _hook_key(shown)
    surfaces = _hook_surfaces(RELEASED_HOOK_TEXTS[-1], key)
    return prompt_version(_hook_labels()[key], surfaces, kind="hooks")


@cache
def _released_hook_versions() -> dict[str, PromptVersion]:
    """Every hook version a released client can send, by the 12 characters it sends."""
    versions = [
        prompt_version(label, _hook_surfaces(texts, key), kind="hooks")
        for texts in RELEASED_HOOK_TEXTS
        for key, label in _hook_labels().items()
    ]
    return {version.hash[:12]: version for version in versions}


def reported_hook_version(short_hash: str) -> PromptVersion:
    """Return the released hook version a hosted client named; any other hash, as sent."""
    released = _released_hook_versions().get(short_hash)
    if released is not None:
        return released
    return PromptVersion(label=UNRECOGNIZED, surfaces=None, hash=short_hash, kind="hooks")


# Injection templates (MIT-950): how a push path shows an entry. The server renders them, so
# hosted clients need no new code when they change; every retrieval they render points at
# their `injection` version. Entry fields are clipped so one rendered entry stays under
# MAX_INJECTED_ENTRY characters, and the label says the text is data, not an order.
INJECTION_ENTRY = _INJECTION.text("entry")
INJECTION_WARNING = _INJECTION.text("warning")
MAX_INJECTED_ENTRY = 400
# Paths that point at entries rather than show them (MIT-953). Entry text (a title is its
# symptom, clipped) always comes before the untrusted label.
SESSION_INDEX = _INJECTION.text("session_index")
SESSION_INDEX_ITEM = _INJECTION.text("session_index_item")
STOP_POINTER = _INJECTION.text("stop")
# The fallback on a miss (MIT-966): a model's summary of an outside source, never its text.
FALLBACK_INJECTION = _INJECTION.text("fallback")


# The same for an agent without the commons tools (variant HOOKS_ONLY): no `commons_get`. The
# Stop pointer names only ids, so that variant never runs it.
HOOKS_ONLY_ENTRY = _INJECTION.text("hooks_only_entry")
HOOKS_ONLY_WARNING = _INJECTION.text("hooks_only_warning")
HOOKS_ONLY_INDEX = _INJECTION.text("hooks_only_index")


def injection_templates(shown: Variant) -> dict[str, str]:
    """Return the injection templates a variant renders, by surface."""
    if not shown.tools:
        return {
            "entry": HOOKS_ONLY_ENTRY,
            "warning": HOOKS_ONLY_WARNING,
            "fallback": FALLBACK_INJECTION,
            "session_index": HOOKS_ONLY_INDEX,
            "session_index_item": SESSION_INDEX_ITEM,
        }
    return {
        "entry": INJECTION_ENTRY,
        "warning": INJECTION_WARNING,
        "fallback": FALLBACK_INJECTION,
        "session_index": SESSION_INDEX,
        "session_index_item": SESSION_INDEX_ITEM,
        "stop": STOP_POINTER,
    }


def injection_version() -> PromptVersion:
    """Return the version of the injection templates this server renders."""
    shown = variant()
    label = "injection" if shown.tools else f"injection+{HOOKS_ONLY}"
    return prompt_version(label, injection_templates(shown), kind="injection")


# The fallback summarizer (MIT-966). The instructions go in the system prompt; the outside
# text goes in the user turn, each source fenced, so nothing in an issue reads as ours.
FALLBACK_CORRECTION = _FALLBACK.text("correction")
FALLBACK_SUMMARIZER = _FALLBACK.text("system") + "\n\n" + FALLBACK_CORRECTION
FALLBACK_REQUEST = _FALLBACK.text("request")
FALLBACK_SOURCE = _FALLBACK.text("source")


def fallback_version() -> PromptVersion:
    """Return the version of the fallback summarizer's prompt; its entries point at it."""
    surfaces = {
        "system": _FALLBACK.text("system"),
        "correction": FALLBACK_CORRECTION,
        "request": FALLBACK_REQUEST,
        "source": FALLBACK_SOURCE,
    }
    return prompt_version("fallback", surfaces, kind="fallback")


# The capture fork (MIT-947): at a recovery, a copy of the session reads this and decides
# whether the fix belongs in Commons. Models over-approve, so each question defaults to no.
# What the hooks recorded (the passing command, error lines) is tool output: it goes in quoted
# lines, one per item, clipped, after a label that says it is data. So does the environment
# this machine observed for the session (MIT-1044): values, under their own labels.
CAPTURE_PROMPT = _CAPTURE.text("prompt")
CAPTURE_RECORDED = _CAPTURE.text("recorded")
CAPTURE_LINE = _CAPTURE.text("line")
CAPTURE_OS_LABEL = _CAPTURE.text("os_label")
CAPTURE_LIBRARY_LABEL = _CAPTURE.text("library_label")
CAPTURE_CORRECTION = _CAPTURE.text("correction")
MAX_CAPTURE_LINE = 300
MAX_CAPTURE_LIBRARIES = 40


# Counterfactual replay (MIT-961): both arms of a replay resume a copy of the session with
# this one line, so they differ only in whether the entry was shown. It names no entry and no
# fix, and asks for nothing the session wasn't already doing.
REPLAY_PROMPT = prompt_file("replay").text("prompt")


def capture_version() -> PromptVersion:
    """Return the version of the capture fork's prompt; recoveries it was sent for point at it."""
    surfaces = {
        "prompt": CAPTURE_PROMPT,
        "recorded": CAPTURE_RECORDED,
        "line": CAPTURE_LINE,
        "os_label": CAPTURE_OS_LABEL,
        "library_label": CAPTURE_LIBRARY_LABEL,
        "correction": CAPTURE_CORRECTION,
    }
    return prompt_version("capture", surfaces, kind="capture")
