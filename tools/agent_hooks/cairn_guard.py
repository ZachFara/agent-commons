"""PreToolUse guard on the Cairn MCP tools, and on Cairn writes through the `taskapp` CLI.

Zach's tickets and agents' tickets share Cairn's "Commons" project. Agents may read anything.
They may create issues only in Commons with the label By AI, and change, label and comment on
issues they created (the owned list kept by record_issue) freely. A `parent_id` they set must
be an issue they created or a Commons ticket labelled For AI. On any other ticket they may
only set the status to In Progress (which claims it), and only on a Commons ticket labelled
For AI (asked of Cairn through `taskapp`), and comment once it is claimed. Relations: any
between two agent issues; with one of Zach's tickets only `related`, or `part_of` from an
agent issue (the child) to a parent it may set; removing one needs agent issues at both ends.
Every other write (delete, archive, bulk update, undo, `api_call`...) is denied with exit code
2. Coders get no Cairn writes at all, and no Cairn tools.

bash_guard sends `taskapp` commands to check_taskapp: reads pass, the writes that match an MCP
tool (`issue update`, `comment add`, `label add`, `relation add|remove`) get that tool's check,
and every other form is denied, as is any long option a command doesn't take (its arity is
unknown) and help (`help`, `-h`) anywhere but right after a command path. Claims and new
issues go through the MCP tools, the only ones record_issue sees.

Entry script: .claude/hooks/cairn_guard.sh. Tests: server/tests/test_agent_hooks.py.
"""

import json
import subprocess
import sys
from collections.abc import Callable

from tools.agent_hooks import state

READ_PREFIXES = ("get_", "list_", "search_", "similar_", "query_")
READ_TOOLS = frozenset(
    {
        "guide",
        "api_list",
        "api_describe",
        "forecast",
        "metrics",
        "insights_progress",
        "insights_velocity",
        "workspace_status",
        "undo_status",
    }
)
# Cairn takes a project or label by name (any case) or id; these are Commons's and By AI's.
COMMONS_PROJECT = frozenset({"commons", "13"})
BY_AI = frozenset({"by ai", "4"})
FOR_AI = frozenset({"for ai", "5"})

Lists = tuple[frozenset[str], frozenset[str]]  # (owned, claimed), lowercased keys


def check_fields(fields: dict[str, object], *, creating: bool) -> str | None:
    """Return why an issue's new fields leave the Commons project or drop By AI, or None."""
    if (creating or "project_id" in fields) and state.normalized(
        fields.get("project_id")
    ) not in COMMONS_PROJECT:
        return "agent issues stay in the Commons project (project_id 'Commons')"
    labels = fields.get("label_ids")
    if creating or labels is not None:
        names = labels if isinstance(labels, list) else []
        if not any(state.normalized(label) in BY_AI for label in names):
            return "every agent issue carries the label By AI (label_ids)"
    return None


def cairn_issue(*args: str) -> dict[str, object] | None:
    """Return the issue `taskapp --json <args>` prints, or None if Cairn can't give one."""
    try:
        result = subprocess.run(
            ["taskapp", "--json", *args], capture_output=True, text=True, check=False, timeout=30
        )
        issue = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
    return issue if isinstance(issue, dict) else None


def lookup(key: str) -> dict[str, object] | None:
    """Return the Cairn issue with this key; None if it isn't a plain key or isn't found."""
    # A plain key only: anything else could reach taskapp as an option (`--db=...`).
    return cairn_issue("issue", "get", key.upper()) if state.IDENTIFIER.fullmatch(key) else None


def workable(issue: dict[str, object] | None) -> bool:
    """Return whether an issue is a Commons ticket labelled For AI."""
    if issue is None or state.normalized(issue.get("project_id")) not in COMMONS_PROJECT:
        return False
    labels = issue.get("label_ids")
    return isinstance(labels, list) and any(state.normalized(x) in FOR_AI for x in labels)


def may_parent(issue: dict[str, object] | None, owned: frozenset[str]) -> bool:
    """Return whether an agent issue may be a child of `issue`: an agent's, or a For AI one."""
    return issue is not None and (state.normalized(issue.get("key")) in owned or workable(issue))


def check_parent(fields: dict[str, object], owned: frozenset[str]) -> str | None:
    """Return why a new `parent_id` (an issue id) is denied, or None. Clearing it is allowed."""
    parent = fields.get("parent_id")
    if parent is None or may_parent(
        cairn_issue("api", "call", "issues_get", "--args", json.dumps({"id": parent})), owned
    ):
        return None
    return "parent_id must be an agent-created issue or a Commons ticket labelled For AI"


def check_create(arguments: dict[str, object], lists: Lists) -> str | None:
    """Return why a create_issue call is denied, or None if it is allowed."""
    return check_fields(arguments, creating=True) or check_parent(arguments, lists[0])


def check_update(arguments: dict[str, object], lists: Lists) -> str | None:
    """Return why an update_issue call is denied, or None if it is allowed."""
    raw, patch = arguments.get("key"), arguments.get("patch")
    if not isinstance(raw, str) or not state.IDENTIFIER.fullmatch(raw):
        return "update_issue needs a plain issue key (MIT-123), nothing around it"
    if not isinstance(patch, dict):
        return "update_issue needs a patch object"
    if raw.lower() in lists[0]:
        return check_fields(patch, creating=False) or check_parent(patch, lists[0])
    return check_claim(raw, patch)


def check_claim(key: str, patch: dict[str, object]) -> str | None:
    """Return why a change to one of Zach's tickets is denied: only claiming a For AI one."""
    if set(patch) != {"status_id"} or state.normalized(patch["status_id"]) not in state.IN_PROGRESS:
        return (
            f"{key.upper()} is not an agent-created issue (.agents/cairn-owned-issues.txt): on "
            "Zach's tickets agents may only set status_id 'In Progress', nothing else"
        )
    if workable(lookup(key)):
        return None
    return f"agents claim only Commons tickets labelled For AI; Cairn has {key.upper()} otherwise"


def check_comment(arguments: dict[str, object], lists: Lists) -> str | None:
    """Return why an add_comment call is denied, or None if it is allowed."""
    if state.normalized(arguments.get("key")) in lists[0] | lists[1]:
        return None
    return "agents comment only on issues they created or moved to In Progress"


def relation_ends(arguments: dict[str, object]) -> tuple[str, str, str]:
    """Return a relation's from key, kind and to key, normalized."""
    return (
        state.normalized(arguments.get("from_key")),
        state.normalized(arguments.get("kind")),
        state.normalized(arguments.get("to_key")),
    )


def check_relation(arguments: dict[str, object], lists: Lists) -> str | None:
    """Return why an add_relation call is denied, or None if it is allowed.

    `blocks`, `duplicate` and the rest would change how Zach's ticket reads, so with one of
    his tickets at an end only `related`, or `part_of` from an agent issue, may be added.
    """
    source, kind, target = relation_ends(arguments)
    owned = lists[0]
    if {source, target} <= owned or (kind == "related" and owned & {source, target}):
        return None
    if kind == "part_of" and source in owned and may_parent(lookup(target), owned):
        return None
    return (
        "with one of Zach's tickets at an end, agents add only `related`, or `part_of` from an "
        "agent-created issue to an agent-created or For AI Commons one"
    )


def check_unlink(arguments: dict[str, object], lists: Lists) -> str | None:
    """Return why a remove_relation call is denied, or None if it is allowed."""
    source, _, target = relation_ends(arguments)
    if {source, target} <= lists[0]:
        return None
    return "agents remove only relations between issues they created"


def check_label(arguments: dict[str, object], lists: Lists) -> str | None:
    """Return why a label_add or label_remove call is denied, or None."""
    if state.normalized(arguments.get("key")) in lists[0]:
        return None
    return "agents change labels only on issues they created"


WRITE_CHECKS: dict[str, Callable[[dict[str, object], Lists], str | None]] = {
    "create_issue": check_create,
    "update_issue": check_update,
    "add_comment": check_comment,
    "add_relation": check_relation,
    "remove_relation": check_unlink,
    "label_add": check_label,
    "label_remove": check_label,
}


def reason_to_deny(event: dict[str, object]) -> str | None:
    """Return why this Cairn tool call is denied, or None if it is allowed."""
    name = str(event.get("tool_name", "")).rsplit("__", 1)[-1]
    if event.get("agent_type") == "coder":
        return "coders have no Cairn access; return DONE or BLOCKED to the orchestrator"
    if name.startswith(READ_PREFIXES) or name in READ_TOOLS:
        return None
    check = WRITE_CHECKS.get(name)
    if check is None:
        allowed = ", ".join(WRITE_CHECKS)
        return f"{name} is a Cairn write agents may not make; only {allowed}"
    return check(state.tool_input(event), (state.owned_issues(), state.claimed_issues()))


# ---------------------------------------------------------------------- the taskapp CLI

TASKAPP_HELP = frozenset({"-h", "--help", "-V", "--version"})  # print and exit, run nothing
# taskapp's long options, by command; a name ending in "=" takes the next word as its value.
# Any other long option is denied: the guard couldn't tell whether it hides the next word.
TASKAPP_GLOBAL_OPTIONS = "--db= --json --agent="
# Commands that only read, by their leading words (any arguments may follow), and options.
TASKAPP_READS: dict[tuple[str, ...], str] = {
    **dict.fromkeys([("guide",), ("history",), ("stale",), ("next",), ("waiting",)], ""),
    **dict.fromkeys([("shutdown",), ("icons",), ("colors",), ("issue", "get")], ""),
    **dict.fromkeys([("issue", "links"), ("comment", "list"), ("label", "list")], ""),
    **dict.fromkeys([("archive", "list"), ("api", "list"), ("api", "describe")], ""),
    **dict.fromkeys([("decision", "get"), ("view", "list"), ("view", "templates")], ""),
    **dict.fromkeys([("status", "list"), ("project", "list"), ("project", "statuses")], ""),
    **dict.fromkeys([("cycle", "list"), ("goal", "list")], ""),
    ("metrics",): "--range= --cycle= --project= --label= --points",
    ("forecast",): "--project= --cycle=",
    ("issue", "list"): (
        "--project= --status= --not-status= --open --priority= --label= --sort= --limit="
    ),
    ("issue", "search"): "--limit=",
    ("issue", "similar"): "--project= --limit=",
    ("decision", "list"): "--status=",
    ("view", "query"): "--def= --id=",
    ("insights", "progress"): "--project= --cycle= --view= --measure= --from= --to=",
    ("insights", "velocity"): "--project= --cycle= --view= --measure= --periods=",
}
# Commands that read only without a subcommand: `inbox` lists, `inbox process KEY` writes.
TASKAPP_BARE_READS = {"inbox": "--limit=", "plan": "--date=", "features": ""}
# Commands with subcommands, where `help` after them is clap's help; after `add` or `setup`
# it is an argument, so `taskapp add help` creates an issue.
TASKAPP_GROUPS = frozenset(
    {
        *("api", "issue", "archive", "view", "status", "property", "project", "cycle"),
        *("focus", "event", "label", "comment", "relation", "pin", "attachment", "template"),
        *("insights", "inbox", "plan", "features", "backup", "sync", "decision", "goal"),
        "import",
    }
)
# Writes that match an MCP tool: its name, its argument names for the words that follow, and
# the command's own options (only --json and --agent, global, on the others).
TASKAPP_WRITES = {
    ("issue", "update"): (
        "update_issue",
        ("key",),
        (
            "--title= --description= --priority= --status= --due= --clear-due --points="
            " --clear-points --start= --estimate= --project= --hide-until= --solution= --depth="
        ),
    ),
    ("comment", "add"): ("add_comment", ("key", "body"), ""),
    ("label", "add"): ("label_add", ("key", "label"), ""),
    ("relation", "add"): ("add_relation", ("from_key", "kind", "to_key"), ""),
    ("relation", "remove"): ("remove_relation", ("from_key", "kind", "to_key"), ""),
}
TASKAPP_OPTIONS: dict[tuple[str, ...], str] = {
    **TASKAPP_READS,
    **{(name,): options for name, options in TASKAPP_BARE_READS.items()},
    **{path: write[2] for path, write in TASKAPP_WRITES.items()},
}
# `taskapp issue update` options as update_issue patch fields; None changes nothing.
UPDATE_FIELDS: dict[str, str | None] = {
    "--json": None,
    "--agent": None,
    "--status": "status_id",
    "--project": "project_id",
    "--start": "start_date",
    "--estimate": "estimate_minutes",
    "--hide-until": "hidden_until",
    "--clear-due": "due",
    "--clear-points": "points",
    **{f"--{name}": name for name in ("title", "description", "priority", "due", "points")},
    **{f"--{name}": name for name in ("solution", "depth")},
}


def taskapp_options(words: list[str]) -> dict[str, bool]:
    """Return the long options taskapp takes after these positional words: True takes a value."""
    spec = " ".join(
        [TASKAPP_GLOBAL_OPTIONS]
        + [own for path, own in TASKAPP_OPTIONS.items() if tuple(words[: len(path)]) == path]
    )
    return {name.rstrip("="): name.endswith("=") for name in spec.split()}


def taskapp_parts(args: list[str]) -> tuple[list[str], dict[str, str], bool]:
    """Return a taskapp command's positional words, its long options, and whether it asks for help.

    Raise ValueError on a short option other than -h or -V (taskapp has none to read), and on a
    long option the command so far doesn't take.
    """
    positionals: list[str] = []
    options: dict[str, str] = {}
    helps = False
    words = iter(args)
    for arg in words:
        if arg == "--":
            positionals += words
        elif arg in TASKAPP_HELP:
            helps = True
        elif arg.startswith("--"):
            name, equals, value = arg.partition("=")
            takes = taskapp_options(positionals).get(name)
            if takes is None or (equals and not takes):
                where = " ".join(["taskapp", *positionals[:2], name])
                msg = f"{where}: an option the guard doesn't know there"
                raise ValueError(msg)
            options[name] = value if equals or not takes else next(words, "")
        elif arg.startswith("-") and arg != "-":
            msg = f"taskapp {arg}: the guard reads only long options; spell it out"
            raise ValueError(msg)
        else:
            positionals.append(arg)
    return positionals, options, helps


def is_help_path(words: list[str]) -> bool:
    """Return whether a help flag after these positional words only prints help.

    Only after a command or a group's subcommand, with no argument: after one, taskapp's
    parser may read the flag as data, so the write is checked as usual.
    """
    return len(words) <= 1 or (words[0] in TASKAPP_GROUPS and not words[2:])


def is_taskapp_read(words: list[str]) -> bool:
    """Return whether taskapp's positional words name a command that only reads (or helps)."""
    if not words:
        return True
    if words[0] == "help" or (words[0] in TASKAPP_GROUPS and words[1:2] == ["help"]):
        return not words[3:]  # clap's help: `help issue update`, `issue help update`
    if words[0] in TASKAPP_BARE_READS:
        return len(words) == 1
    return any(tuple(words[: len(read)]) == read for read in TASKAPP_READS)


def update_patch(options: dict[str, str]) -> dict[str, object]:
    """Return the update_issue patch `taskapp issue update` options make.

    Raise ValueError on an option the guard doesn't know: it might change anything.
    """
    if unknown := sorted(set(options) - set(UPDATE_FIELDS)):
        msg = f"taskapp issue update {', '.join(unknown)}: an option the guard doesn't know"
        raise ValueError(msg)
    return {field: value for name, value in options.items() if (field := UPDATE_FIELDS[name])}


def taskapp_event(words: list[str], options: dict[str, str]) -> dict[str, object] | str:
    """Return the MCP tool call a taskapp write stands for, or why it is denied.

    Raise ValueError when its arguments don't fit the tool's.
    """
    write = TASKAPP_WRITES.get((words[0], words[1])) if len(words) > 1 else None
    if write is None:
        return (
            f"taskapp {' '.join(words[:2])} is a Cairn write the guard doesn't allow from Bash;"
            " use the mcp__cairn__ tools (create_issue, update_issue, add_comment...)"
        )
    tool, names, _ = write
    if len(words) != len(names) + 2:
        msg = f"taskapp {words[0]} {words[1]} takes {len(names)} arguments: {', '.join(names)}"
        raise ValueError(msg)
    arguments: dict[str, object] = dict(zip(names, words[2:], strict=True))
    if tool == "update_issue":
        if state.normalized(words[2]) not in state.owned_issues():
            return "taskapp changes only agent-created issues; claim with mcp__cairn__update_issue"
        arguments["patch"] = update_patch(options)
    return {"tool_name": tool, "tool_input": arguments}


def check_taskapp(args: list[str], agent_type: str) -> str | None:
    """Return why a `taskapp` command (its words after `taskapp`) is denied, or None.

    A write with `--db` is denied: the guard's ownership checks describe the default database.
    """
    words, options, helps = taskapp_parts(args)
    if (helps and is_help_path(words)) or is_taskapp_read(words):
        return None
    if "--db" in options:
        return "taskapp --db: the guard allows only reads from another database"
    event = taskapp_event(words, options)
    return event if isinstance(event, str) else reason_to_deny({**event, "agent_type": agent_type})


def main() -> int:
    """Read the hook event and exit 0 (allow) or 2 (deny, reason on stderr)."""
    reason = reason_to_deny(state.read_event())
    return 0 if reason is None else state.deny(reason)


if __name__ == "__main__":
    sys.exit(main())
