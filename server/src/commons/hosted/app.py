"""`commons-server`: everything a hosted deployment serves, on one port (decision 0019).

Cloud Run gives a service one URL, so `/mcp`, `/api/hooks/*`, and the admin dashboard share
one app. MCP runs in stateless HTTP mode, so any instance can answer any request. Agents use
`/mcp` (search and `commons_get`); capture forks use `/capture/mcp`, which adds propose and
report (MIT-1023).
"""

import argparse
import os
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from commons.mcp.call_log import log_calls_to_stdout
from commons.mcp.server import build_server
from commons.service import telemetry
from commons.service.capture import CAPTURE_MCP_PATH
from commons.service.identity import serving_hosted
from commons.store.connection import connect
from commons.store.migrate import apply_migrations
from commons.web.app import UNHANDLED, ConnectionFactory, web_routes
from commons.web.key_errors import ExplainRefusedKeys
from commons.web.telemetry import instrument

DEFAULT_PORT = 8080
SERVICE = "commons-server"


def build_hosted_app(connection: ConnectionFactory = connect) -> Starlette:
    """Compose the hosted app: health checks, hook API and dashboard, then the two MCP apps."""
    mcp_app = build_server(connection, hosted=True).http_app(path="/mcp", stateless_http=True)
    capture_app = build_server(connection, hosted=True, capture=True).http_app(
        path=CAPTURE_MCP_PATH, stateless_http=True
    )

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with mcp_app.lifespan(app), capture_app.lifespan(app):
            yield

    refused = [Middleware(ExplainRefusedKeys, connection=connection)]
    app = Starlette(
        routes=[
            # Cloud Run's front end reserves /healthz (returns its own 404), so /health is the
            # probe path there; /healthz stays for other hosts.
            Route("/health", _health),
            Route("/healthz", _health),
            *web_routes(connection, hosted=True),
            # Each MCP app's one route (streamable HTTP: POST carries messages, DELETE ends a
            # session), declared here so request spans and metrics know it by its path.
            Route("/mcp", mcp_app, methods=["POST", "DELETE"], middleware=refused),
            Route(CAPTURE_MCP_PATH, capture_app, methods=["POST", "DELETE"], middleware=refused),
        ],
        lifespan=lifespan,
        exception_handlers=UNHANDLED,
    )
    return instrument(app)


def _health(_request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


def main(argv: Sequence[str] | None = None) -> None:
    """Serve the hosted app. The port defaults to $PORT (Cloud Run), else 8080."""
    parser = argparse.ArgumentParser(prog="commons-server", description=main.__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="Bind address; 0.0.0.0 in containers.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", DEFAULT_PORT)))
    parser.add_argument(
        "--migrate", action="store_true", help="Apply pending migrations before serving."
    )
    args = parser.parse_args(argv)
    telemetry.configure(SERVICE)
    if args.migrate:
        with connect() as conn:
            apply_migrations(conn)
    host: str = args.host
    port: int = args.port
    log_calls_to_stdout()
    with serving_hosted():
        # Behind a proxy (Cloud Run, Caddy) trust X-Forwarded-Proto so CSRF checks see https.
        uvicorn.run(
            build_hosted_app(), host=host, port=port, proxy_headers=True, forwarded_allow_ips="*"
        )
