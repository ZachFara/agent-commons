"""A capture fork's MCP server with a hosted store: a local proxy to the server's (MIT-1037).

The copy's tool calls (search, propose, report) pass `capture.outgoing` here, on the user's
machine, under the stopping session's privacy mode, before they leave for the server. The
server's capture MCP endpoint and key come from this machine's config, never from the fork's files.
"""

import os
from collections.abc import Callable
from typing import Any

from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server import create_proxy
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from typing_extensions import override

from commons.mcp.errors import INVALID_INPUT, tool_error
from commons.service import agent_text, capture
from commons.service.hook_client import RemoteBackend, remote_client
from commons.service.identity import hosted_server_or_none
from commons.service.local_state import bound_privacy_mode

REFUSED = "A capture fork sends nothing from a session in local mode."
PROPOSE_NAMES = frozenset(propose for _, propose in agent_text.NAMES)


class ForkPrivacy(Middleware):
    """Shape every tool call as the session's mode lets it leave; refuse one that may not."""

    def __init__(self, session_id: str, public: Callable[[], frozenset[str]]) -> None:
        """Shape calls for `session_id`'s fork; `public` gives the library names that may leave."""
        self.session_id = session_id
        self.public = public

    @override
    async def __call__(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        """Rewrite a tool call's arguments; pass everything else through.

        Overrides `__call__`, as `StructuredValidationErrors` does: the dead-code check
        can't see framework hooks.
        """
        if context.method != "tools/call":
            return await call_next(context)
        mode = bound_privacy_mode(self.session_id)  # read per call: the blame rule may drop it
        public = self.public()
        arguments = dict(context.message.arguments or {})
        environment = arguments.get("environment")
        if context.message.name in PROPOSE_NAMES and isinstance(environment, dict):
            # Filled before it is shaped, so the observed values pass `outgoing` too (MIT-1044).
            arguments["environment"] = capture.with_observed(
                environment, capture.fork_observed(), None if mode == "full_trace" else public
            )
        shaped = capture.outgoing(arguments, mode, public)
        if shaped is None:
            raise tool_error(INVALID_INPUT, REFUSED)
        message = context.message.model_copy(update={"arguments": shaped})
        return await call_next(context.copy(message=message))


def build_fork_proxy(
    upstream: Client[Any] | FastMCP[Any], session_id: str, public: Callable[[], frozenset[str]]
) -> FastMCP[Any]:
    """Return a proxy to `upstream` whose tool calls pass `ForkPrivacy` for `session_id`."""
    proxy = create_proxy(upstream, name="commons")
    proxy.add_middleware(ForkPrivacy(session_id, public))
    return proxy


def run_fork_proxy() -> None:
    """Serve the proxy over stdio for the fork whose session `COMMONS_FORK_SESSION` names.

    Without that session (not a fork) or a joined server, it doesn't start.
    """
    session_id = os.environ.get("COMMONS_FORK_SESSION")
    server = hosted_server_or_none()
    if not session_id or server is None:
        msg = "--fork-proxy runs only inside a capture fork, on a machine joined to a server."
        raise SystemExit(msg)
    url, key = server

    def public() -> frozenset[str]:
        with remote_client(url, key) as client:
            return RemoteBackend(client).public_packages()

    transport = StreamableHttpTransport(
        url.rstrip("/") + capture.CAPTURE_MCP_PATH, headers={"Authorization": f"Bearer {key}"}
    )
    build_fork_proxy(Client(transport), session_id, public).run(show_banner=False)
