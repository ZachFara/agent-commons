"""A hosted capture fork's calls pass the client's privacy rules before they leave (MIT-1037)."""

import uuid
from pathlib import Path
from typing import Any

import pytest
from fastmcp import FastMCP

from commons.mcp.fork_proxy import REFUSED, build_fork_proxy
from commons.privacy.redaction import scrub_json
from commons.service import capture
from commons.service.local_state import bind_privacy_mode
from mcp_client import call

PLANTED = "ghp_" + "t" * 36
PROPOSAL: dict[str, Any] = {
    "symptom": "ImportError in /Users/jdoe/acme/billing.py",
    "fix": f"export GITHUB_TOKEN={PLANTED}, then pin requests",
    "environment": {
        "language": "python 3.12",
        "libraries": {"requests": "2.31", "acme-ledger": "4"},
    },
}
PUBLIC = frozenset({"requests", "pytest"})


def upstream() -> tuple[FastMCP, list[dict[str, Any]]]:
    """A stand-in for the server's MCP endpoint that records what reaches it."""
    received: list[dict[str, Any]] = []
    server = FastMCP("server")

    @server.tool
    def propose(symptom: str, fix: str, environment: dict[str, Any]) -> dict[str, str]:
        received.append({"symptom": symptom, "fix": fix, "environment": environment})
        return {"status": "pending"}

    return server, received


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    return str(uuid.uuid4())


def test_outside_full_trace_only_scrubbed_text_and_public_libraries_leave() -> None:
    sent = capture.outgoing(PROPOSAL, "entry", PUBLIC)
    assert sent is not None
    assert PLANTED not in str(sent)
    assert "/Users/jdoe/" not in str(sent)
    assert sent["environment"] == {"language": "python 3.12", "libraries": {"requests": "2.31"}}


def test_full_trace_keeps_library_names_but_still_scrubs() -> None:
    sent = capture.outgoing(PROPOSAL, "full_trace", PUBLIC)
    assert sent is not None
    assert PLANTED not in str(sent)
    assert sent["environment"] == PROPOSAL["environment"]


@pytest.mark.parametrize(
    ("tool", "shared"),
    [
        ("requests 2.31.0", "requests 2.31.0"),
        ("requests git+https://github.com/acme/requests.git#abc", "requests"),
        ("requests 2.31.0+acme.internal", "requests"),
        ("requests /Users/jdoe/acme/requests", "requests"),
        ("docker 24.0", "docker 24.0"),  # a common tool names no one
        ("acme-cli 1.2.0", None),
        ("make deploy-acme-ledger", "make"),  # arguments, not a version
        ("pytest --project acme-ledger", "pytest"),
        ("git 2.43 acme", "git"),
        ("python 3.12.4 (CPython)", None),  # `python` is neither a package nor a common tool
    ],
)
def test_outside_full_trace_a_tool_leaves_as_a_library_would(tool: str, shared: str | None) -> None:
    """Whoever set `tool`, the fork or the fill: a public name, its version only if plain."""
    sent = capture.outgoing({"environment": {"tool": tool}}, "entry", PUBLIC)
    assert sent is not None
    assert sent["environment"] == ({"tool": shared} if shared else {})
    whole: dict[str, object] = {"environment": {"tool": tool}}
    assert capture.outgoing(whole, "full_trace", PUBLIC) == scrub_json(whole)  # only scrubbed


def test_local_mode_sends_nothing() -> None:
    assert capture.outgoing(PROPOSAL, "local", PUBLIC) is None


def test_the_proxy_shapes_each_call_by_the_sessions_mode_at_that_moment(session: str) -> None:
    """A session the git-blame rule dropped to entry sends as entry from that call on."""
    server, received = upstream()
    proxy = build_fork_proxy(server, session, lambda: PUBLIC)
    bind_privacy_mode(session, "full_trace")

    assert call(proxy, "propose", PROPOSAL) == {"status": "pending"}
    bind_privacy_mode(session, "entry")  # as `on_tool_use` does when blame finds others' code
    assert call(proxy, "propose", PROPOSAL) == {"status": "pending"}

    full, entry = received
    assert PLANTED not in str(received)
    assert full["environment"]["libraries"] == {"requests": "2.31", "acme-ledger": "4"}
    assert entry["environment"]["libraries"] == {"requests": "2.31"}


def test_the_proxy_refuses_every_call_from_a_local_session(session: str) -> None:
    server, received = upstream()
    bind_privacy_mode(session, "local")

    result = call(build_fork_proxy(server, session, lambda: PUBLIC), "propose", PROPOSAL)

    assert result["error"]["message"] == REFUSED
    assert received == []
