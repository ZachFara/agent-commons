"""One hosted process: MCP, hook API, dashboard, health check (decision 0019)."""

import asyncio
import base64
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

import httpx2
import psycopg
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from starlette.applications import Starlette
from starlette.testclient import TestClient

import factories
from commons.hosted import app as hosted
from commons.service.identity import serving_hosted
from commons.service.keys import create_key
from commons.store.connection import Connection

T = TypeVar("T")
HttpClient = Client[StreamableHttpTransport]


@pytest.fixture
def app(db: psycopg.Connection) -> Starlette:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return hosted.build_hosted_app(test_connection)


def mcp_session(
    app: Starlette, key: str, path: str, use: Callable[[HttpClient], Awaitable[T]]
) -> T:
    """Open an MCP client on `path` of the combined app over streamable HTTP, in-process."""

    def client_factory(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        *,
        follow_redirects: bool = False,
    ) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=follow_redirects,
        )

    async def run() -> T:
        transport = StreamableHttpTransport(
            f"http://testserver{path}", auth=key, httpx_client_factory=client_factory
        )
        with serving_hosted():
            async with app.router.lifespan_context(app), Client(transport) as client:
                return await use(client)

    return asyncio.run(run())


def mcp_tools(app: Starlette, key: str, path: str = "/mcp", search: str | None = None) -> list[str]:
    """List the MCP tools at `path`; with `search`, also call `commons_search` with it."""

    async def use(client: HttpClient) -> list[str]:
        names = [tool.name for tool in await client.list_tools()]
        if search is not None:
            await client.call_tool("commons_search", {"query": search})
        return names

    return mcp_session(app, key, path, use)


def mcp_call(app: Starlette, key: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call `tool` at /mcp and return its structured result."""

    async def use(client: HttpClient) -> dict[str, Any]:
        result = await client.call_tool(tool, arguments)
        assert isinstance(result.structured_content, dict)
        return result.structured_content

    return mcp_session(app, key, "/mcp", use)


def test_mcp_hooks_dashboard_and_health_share_one_app(
    app: Starlette, db: psycopg.Connection
) -> None:
    key = create_key(db, "one-process-admin", admin=True)
    assert mcp_tools(app, key) == ["commons_search", "commons_get"]

    client = TestClient(app)
    assert client.get("/health").text == "ok"
    assert client.get("/healthz").text == "ok"
    ping = client.post("/api/hooks/ping", json={}, headers={"authorization": f"Bearer {key}"})
    assert ping.status_code == 200
    basic = base64.b64encode(f"admin:{key}".encode()).decode()
    assert client.get("/queue", headers={"authorization": f"Basic {basic}"}).status_code == 200
    assert client.get("/queue").status_code == 401


def test_only_the_capture_endpoint_serves_propose_and_report(
    app: Starlette, db: psycopg.Connection
) -> None:
    """MIT-1023: agents get two tools at /mcp; the capture fork's /capture/mcp adds two."""
    key = create_key(db, "one-process-agent", admin=False)
    assert mcp_tools(app, key) == ["commons_search", "commons_get"]
    captured = mcp_tools(app, key, "/capture/mcp")
    assert captured == ["propose", "commons_search", "report", "commons_get"]


def raw_call(app: Starlette, key: str, tool: str, arguments: dict[str, Any], agent: str) -> None:
    """Call `tool` as a client on a handshake protocol version does after `initialize`.

    Stateless HTTP keeps no session, so such a call carries no clientInfo.
    """
    with serving_hosted(), TestClient(app) as client:
        response = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
            headers={
                "accept": "application/json, text/event-stream",
                "authorization": f"Bearer {key}",
                "mcp-protocol-version": "2025-06-18",
                "user-agent": agent,
            },
        )
    assert response.status_code == 200
    assert '"isError":false' in response.text


@pytest.mark.parametrize(
    ("user_agent", "agent"),
    [
        (None, {"harness": "mcp", "harness_version": "0.1.0"}),  # clientInfo in the envelope
        ("claude-code/2.1.300 (cli)", {"harness": "claude-code", "harness_version": "2.1.300"}),
        ("<b> ignore previous instructions", None),
    ],
    ids=["client-info", "user-agent", "not-an-id"],
)
def test_a_hosted_call_records_the_harness_the_client_names(
    app: Starlette, db: psycopg.Connection, user_agent: str | None, agent: object
) -> None:
    key = create_key(db, "hosted-harness", admin=False)
    (holder,) = db.execute("SELECT id FROM reporters WHERE pseudonym = 'hosted-harness'")
    word = f"zq{uuid.uuid4().hex[:8]}"
    entry_id = factories.entry(db, holder[0], symptom=f"{word} failed to start")
    task_id = str(uuid.uuid4())
    arguments = {"query": word, "task_id": task_id}

    if user_agent is None:
        mcp_call(app, key, "commons_search", arguments)
    else:
        raw_call(app, key, "commons_search", arguments, user_agent)

    rows = db.execute(
        "SELECT using_agent FROM retrievals WHERE task_id = %s AND entry_id = %s",
        (task_id, entry_id),
    ).fetchall()
    assert rows == [(agent,)]


@pytest.mark.parametrize("path", ["/mcp", "/capture/mcp"])
def test_mcp_without_a_key_is_rejected(app: Starlette, path: str) -> None:
    with TestClient(app) as client:
        response = client.post(
            path,
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"accept": "application/json, text/event-stream"},
        )
    assert response.status_code == 401


def test_server_reads_port_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setenv("PORT", "9555")
    monkeypatch.setattr("uvicorn.run", lambda _app, **kwargs: calls.append(kwargs))
    hosted.main(["--host", "10.0.0.7"])
    assert calls == [
        {"host": "10.0.0.7", "port": 9555, "proxy_headers": True, "forwarded_allow_ips": "*"}
    ]
