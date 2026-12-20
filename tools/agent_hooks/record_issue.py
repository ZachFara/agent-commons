"""PostToolUse on Cairn's create_issue and update_issue: keep the agents' issue lists.

cairn_guard lets agents change and comment on the issues in `.agents/cairn-owned-issues.txt`, so
every issue an agent creates is recorded there by key (MIT-123). An update that sets status
In Progress claims the issue: its key goes to `.agents/claimed-issues.txt`, which allows
comments on it and lets bash_guard pass its key in PR text.

The parser searches the whole response, including JSON inside text content blocks. If a
create's response holds no key, it saves the raw response next to the owned list and exits 2,
so the agent sees the problem instead of losing write access silently.

Entry script: .claude/hooks/record_issue.sh. Tests: server/tests/test_agent_hooks.py.
"""

import json
import sys

from tools.agent_hooks import state


def created_issue(response: object) -> list[str]:
    """Return the key of the issue in a create_issue response (Cairn's `Issue`)."""
    for node in state.walk(response):
        if isinstance(node, dict):
            key = node.get("key")
            if isinstance(key, str) and state.IDENTIFIER.match(key):
                return [key]
    return []


def main() -> int:
    """Record a newly created issue, or the claim an In Progress update makes."""
    event = state.read_event()
    arguments = state.tool_input(event)
    if str(event.get("tool_name", "")).endswith("__update_issue"):
        patch = arguments.get("patch")
        if (
            isinstance(patch, dict)
            and state.normalized(patch.get("status_id")) in state.IN_PROGRESS
        ):
            state.record(state.claimed_path(), [str(arguments.get("key"))])
        return 0
    response = event.get("tool_response")
    references = created_issue(response)
    if references:
        state.record(state.owned_path(), references)
        return 0
    owned = state.owned_path()
    unparsed = owned.parent / "record_issue-unparsed.json"
    unparsed.write_text(json.dumps(response, indent=2), encoding="utf-8")
    return state.deny(
        f"could not find the new issue's key in the response (saved to {unparsed}). "
        f"Add it by hand: echo MIT-<number> >> {owned}, then fix the parser."
    )


if __name__ == "__main__":
    sys.exit(main())
