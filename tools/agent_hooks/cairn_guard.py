"""PreToolUse guard on the Cairn MCP tools.

Zach's tickets and agents' tickets share Cairn's "Commons" project. Agents may read anything.
They may create issues only in Commons with the label By AI, and change, label, link and
comment on issues they created (the owned list kept by record_issue) freely. On any other
ticket they may only set the status to In Progress (which claims it), and comment once it is
claimed. Every other write (delete, archive, bulk update, undo, `api_call`...) is denied with
exit code 2. Coders get no Cairn tools at all.

Entry script: .claude/hooks/cairn_guard.sh. Tests: server/tests/test_agent_hooks.py.
"""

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


def check_create(arguments: dict[str, object], _lists: Lists) -> str | None:
    """Return why a create_issue call is denied, or None if it is allowed."""
    return check_fields(arguments, creating=True)


def check_update(arguments: dict[str, object], lists: Lists) -> str | None:
    """Return why an update_issue call is denied, or None if it is allowed."""
    key, patch = state.normalized(arguments.get("key")), arguments.get("patch")
    if not isinstance(patch, dict):
        return "update_issue needs a patch object"
    if key in lists[0]:
        return check_fields(patch, creating=False)
    if set(patch) == {"status_id"} and state.normalized(patch["status_id"]) in state.IN_PROGRESS:
        return None
    return (
        f"{key.upper()} is not an agent-created issue (.agents/cairn-owned-issues.txt): on Zach's "
        "tickets agents may only set status_id 'In Progress', nothing else"
    )


def check_comment(arguments: dict[str, object], lists: Lists) -> str | None:
    """Return why an add_comment call is denied, or None if it is allowed."""
    if state.normalized(arguments.get("key")) in lists[0] | lists[1]:
        return None
    return "agents comment only on issues they created or moved to In Progress"


def check_relation(arguments: dict[str, object], lists: Lists) -> str | None:
    """Return why an add_relation or remove_relation call is denied, or None."""
    ends = (state.normalized(arguments.get(field)) for field in ("from_key", "to_key"))
    if any(end in lists[0] for end in ends):
        return None
    return "a relation needs an agent-created issue at one end"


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
    "remove_relation": check_relation,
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


def main() -> int:
    """Read the hook event and exit 0 (allow) or 2 (deny, reason on stderr)."""
    reason = reason_to_deny(state.read_event())
    return 0 if reason is None else state.deny(reason)


if __name__ == "__main__":
    sys.exit(main())
