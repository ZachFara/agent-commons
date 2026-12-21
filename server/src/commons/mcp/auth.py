"""Bearer API keys for hosted mode (decision 0018)."""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from uuid import UUID

import anyio
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.dependencies import get_access_token, get_context, get_http_headers
from typing_extensions import override

from commons.domain.errors import NotPermittedError
from commons.domain.keys import KeyCheck
from commons.domain.models import Agent
from commons.service import events
from commons.service.identity import acting_as, calling_agent, refuse_if_switched
from commons.service.keys import check_key
from commons.store.connection import Connection

ConnectionFactory = Callable[[], AbstractContextManager[Connection]]


class ApiKeyVerifier(TokenVerifier):
    """Accept active agent and admin keys; unknown keys get 401, review keys 403 (0032)."""

    def __init__(self, connection: ConnectionFactory) -> None:
        """Look keys up through `connection`."""
        super().__init__(required_scopes=["agent"])
        self._connection = connection

    @override
    async def verify_token(self, token: str) -> AccessToken | None:
        check = await anyio.to_thread.run_sync(self._lookup, token)
        if check.holder is None:
            events.event(
                "key_refused",
                severity="WARNING",
                where="/mcp",
                problem=check.problem or "unknown",
                key=events.short_key(token),
            )
            return None
        holder = check.holder
        return AccessToken(
            token=token,
            client_id=str(holder.reporter_id),
            scopes=list(holder.scopes()),
            claims={
                "reporter_id": str(holder.reporter_id),
                "privacy": holder.privacy_default,
                "test": holder.test,
                "key_id": str(holder.key_id),
            },
        )

    def _lookup(self, token: str) -> KeyCheck:
        with self._connection() as conn:
            return check_key(conn, token)


@contextmanager
def calling_reporter() -> Iterator[None]:
    """Act as the request's key holder in hosted mode, and as the MCP client that called."""
    with calling_agent(_client_agent()), _key_holder():
        yield


def _client_agent() -> Agent:
    """Return the harness the MCP client named (note §17): its clientInfo, else User-Agent.

    Hosted MCP is stateless HTTP: a client on a handshake protocol version sent clientInfo
    only in its `initialize` request, so later calls fall back to the User-Agent's first
    product (`name/version`). Over stdio there are no headers and nothing else is known.
    """
    params = get_context().session.client_params
    if params is not None:
        return Agent.named(params.client_info.name, params.client_info.version)
    product = get_http_headers().get("user-agent", "").split(" ", 1)[0]
    name, _, version = product.partition("/")
    return Agent.named(name, version)


@contextmanager
def _key_holder() -> Iterator[None]:
    """Act as the request's key holder in hosted mode; do nothing over local stdio."""
    token = get_access_token()
    if token is None:
        refuse_if_switched()
        yield
        return
    if token.claims.get("privacy") == "local":
        msg = (
            "Your privacy mode is `local`, so nothing you do is sent to a hosted server "
            "(decision 0014). Ask the admin to change your mode to use this server."
        )
        raise NotPermittedError(msg)
    key = token.claims.get("key_id")
    with acting_as(
        UUID(str(token.claims["reporter_id"])),
        test=token.claims.get("test") is True,
        key_id=UUID(str(key)) if key else None,
    ):
        yield


def require_review_scope() -> None:
    """Refuse a hosted review unless the key may review (decision 0032).

    Agent keys propose, so letting them approve would let a proposer approve its own entry.
    Local stdio is the owner's own store, so it may review there.
    """
    token = get_access_token()
    if token is not None and "review" not in token.scopes:
        msg = (
            "Reviewing entries needs a key with the review scope; agent keys can't approve "
            "or reject. A reviewer can use the dashboard queue instead."
        )
        raise NotPermittedError(msg)
