"""PostToolUse on Cairn's create_issue and update_issue: keep the agents' issue lists.

cairn_guard lets agents change and comment on the issues in `.agents/cairn-owned-issues.txt`, so
every issue an agent creates is recorded there by key (MIT-123). An update that sets status
In Progress claims the issue: its key goes to `.agents/claimed-issues.txt`, which allows
comments on it and lets bash_guard pass its key in PR text. Both keys come from Cairn's
response (the issue it actually created or changed), never from the agent's arguments.

The parser searches the whole response, including JSON inside text content blocks. If a
response holds no key, it saves the raw response next to the owned list and exits 2, so the
agent sees the problem instead of losing write access silently.

Entry script: .claude/hooks/record_issue.sh. Tests: server/tests/test_agent_hooks.py.
"""

import json
import sys
from pathlib import Path

from tools.agent_hooks import state


def issue_key(response: object) -> list[str]:
    """Return the key of the issue in a create_issue or update_issue response (an `Issue`)."""
    for node in state.walk(response):
        if isinstance(node, dict):
            key = node.get("key")
            if isinstance(key, str) and state.IDENTIFIER.fullmatch(key):
                return [key]
    return []


def record_from(response: object, path: Path) -> int:
    """Record the response's issue key in `path`; exit 2 if it holds none."""
    if keys := issue_key(response):
        state.record(path, keys)
        return 0
    unparsed = path.parent / "record_issue-unparsed.json"
    unparsed.write_text(json.dumps(response, indent=2), encoding="utf-8")
    return state.deny(
        f"could not find the issue's key in the response (saved to {unparsed}). "
        f"Add it by hand: echo MIT-<number> >> {path}, then fix the parser."
    )


def main() -> int:
    """Record a newly created issue, or the claim an In Progress update makes."""
    event = state.read_event()
    response = event.get("tool_response")
    if str(event.get("tool_name", "")).endswith("__update_issue"):
        patch = state.tool_input(event).get("patch")
        if (
            isinstance(patch, dict)
            and state.normalized(patch.get("status_id")) in state.IN_PROGRESS
        ):
            return record_from(response, state.claimed_path())
        return 0
    return record_from(response, state.owned_path())


if __name__ == "__main__":
    sys.exit(main())
