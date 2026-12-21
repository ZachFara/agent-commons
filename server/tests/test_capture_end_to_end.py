"""Hooks -> recovery -> fork -> entry, with nothing stubbed but `claude` (MIT-1021).

Stop starts the real detached `commons capture run`, which runs a stand-in `claude` that does
what the fork would: it reads the MCP config it was given and proposes through that server,
the local stdio one or a hosted server's `/mcp` (a real `commons-server` app on a local port).
Everything commits, so each test has a database of its own: other tests read the session
database's recoveries.
"""

import contextvars
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
import uvicorn
from psycopg import sql
from psycopg.conninfo import make_conninfo

from commons.cli.main import main
from commons.hosted.app import build_hosted_app
from commons.service import capture, hook_client
from commons.service.hook_client import HookBackend, LocalBackend, RemoteBackend, remote_client
from commons.service.identity import save_server, serving_hosted
from commons.service.keys import create_key
from commons.store.connection import connect
from commons.store.migrate import apply_migrations
from conftest import ADMIN_URL
from test_capture import HOOK_VERSION, recover

REAL_LAUNCH = capture.launch  # conftest replaces it in every other test
WAIT_SECONDS = 60
SYMPTOM = "quokkaflux ledger rounding drifts after the zarnwell upgrade"
# A stand-in for `claude -p --resume <session> --fork-session ...`: as the copy would, it
# proposes through the one MCP server it was given, under the prompt's task id.
FAKE_CLAUDE = """
import asyncio, json, os, re, sys
from fastmcp import Client
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport

args = sys.argv[1:]
with open(os.environ["FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
flags = dict(arg.partition("=")[::2] for arg in args if arg.startswith("--"))
with open(flags["--mcp-config"], encoding="utf-8") as config:
    server = json.load(config)["mcpServers"]["commons"]
if server.get("type") == "http":
    transport = StreamableHttpTransport(server["url"], headers=server["headers"])
else:  # Claude Code starts a stdio server on its own environment
    transport = StdioTransport(server["command"], server.get("args", []), env=dict(os.environ))
task_id = re.search(r"Use task_id (\\S+) ", args[-1])[1]
proposal = {
    "symptom": os.environ["FAKE_CLAUDE_SYMPTOM"],
    "environment": {"language": "python 3.12"},
    "cause": "The upgrade rounds half to even.",
    "fix": "Pass rounding=ROUND_HALF_UP to the ledger.",
    "domains": ["python"],
    "task_id": task_id,
    "model": "claude-sonnet-4-5",
}

async def propose():
    async with Client(transport) as client:
        await client.call_tool("propose", proposal)

asyncio.run(propose())
usage = {"input_tokens": 5, "output_tokens": 7}
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "result": "proposed", "usage": usage, "num_turns": 2, "duration_ms": 10}))
"""


@pytest.fixture
def database_url() -> Iterator[str]:
    """A migrated database of this test's own (as `fresh_store` in `test_cli_utilities.py`)."""
    name = f"commons_capture_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        url = make_conninfo(ADMIN_URL, dbname=name)
        with psycopg.connect(url) as conn:
            apply_migrations(conn)
        yield url
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def machine(database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """This machine: its store, a `claude` on PATH that is the stand-in, and real launches."""
    monkeypatch.setenv("COMMONS_DATABASE_URL", database_url)
    monkeypatch.setenv("COMMONS_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("COMMONS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "claude.log"))
    monkeypatch.setenv("FAKE_CLAUDE_SYMPTOM", f"{SYMPTOM} {uuid.uuid4().hex}")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "claude"
    fake.write_text(f"#!{sys.executable}\n{FAKE_CLAUDE}", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    forks: list[subprocess.Popen[bytes]] = []

    def launch(recovery_id: uuid.UUID, session_id: str, cwd: str) -> subprocess.Popen[bytes]:
        forks.append(REAL_LAUNCH(recovery_id, session_id, cwd))  # kept, to be waited for
        return forks[-1]

    monkeypatch.setattr(capture, "launch", launch)
    project = tmp_path / "project"
    project.mkdir()
    yield project
    for fork in forks:
        fork.wait(WAIT_SECONDS)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@pytest.fixture
def hosted_server(machine: Path) -> Iterator[str]:
    """`commons-server`'s app on a local port, in hosted mode, on the session database."""
    del machine  # its COMMONS_DATABASE_URL is the server's store
    port = free_port()
    with serving_hosted():
        context = contextvars.copy_context()
    server = uvicorn.Server(
        uvicorn.Config(build_hosted_app(), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=context.run, args=(server.run,), daemon=True)
    thread.start()
    deadline = time.monotonic() + WAIT_SECONDS
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    assert server.started
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(WAIT_SECONDS)


def recover_and_stop(backend: HookBackend, session: str, cwd: Path) -> uuid.UUID:
    """Run the hooks: a recovery, then Stop. Return the task id."""
    task_id = hook_client.on_session_start(backend, session, "claude-sonnet-4-5", HOOK_VERSION)
    recover(backend, session)
    hook_client.on_stop(backend, session, None, str(cwd))
    return task_id


def finished_capture(url: str, task_id: uuid.UUID, log: Path) -> tuple[object, ...]:
    """Wait for the detached fork to finish; return its recovery's status, entry and cost."""
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        with psycopg.connect(url) as conn:
            row = conn.execute(
                "SELECT capture_status::text, captured_entry_id, capture_cost "
                "FROM recoveries WHERE task_id = %s",
                (task_id,),
            ).fetchone()
        assert row, "Stop stored no recovery"
        if row[0] != "forked" or time.monotonic() > deadline:
            assert row[0] == "captured", log.read_text("utf-8") if log.exists() else "no claude"
            return tuple(row)
        time.sleep(0.2)


def assert_captured(url: str, task_id: uuid.UUID, session: str, reporter: str) -> None:
    status, entry_id, cost = finished_capture(url, task_id, Path(os.environ["FAKE_CLAUDE_LOG"]))
    assert status == "captured"
    assert cost == {
        "input_tokens": 5,
        "output_tokens": 7,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "duration_ms": 10,
        "num_turns": 2,
    }
    with psycopg.connect(url) as conn:
        entry = conn.execute(
            "SELECT e.symptom, e.trigger_type::text, r.pseudonym FROM entries e "
            "JOIN reporters r ON r.id = e.created_by WHERE e.id = %s",
            (entry_id,),
        ).fetchone()
    assert entry == (os.environ["FAKE_CLAUDE_SYMPTOM"], "fork", reporter)
    [argv] = [
        json.loads(line)
        for line in Path(os.environ["FAKE_CLAUDE_LOG"]).read_text("utf-8").splitlines()
    ]
    assert f"--resume={session}" in argv
    assert "--fork-session" in argv


def test_a_local_recovery_is_captured_by_default(machine: Path, database_url: str) -> None:
    pseudonym = f"local-forker-{uuid.uuid4().hex[:8]}"
    assert main(["init", "--pseudonym", pseudonym]) == 0  # no capture section: the default
    session = str(uuid.uuid4())

    task_id = recover_and_stop(LocalBackend(connect), session, machine)

    assert_captured(database_url, task_id, session, pseudonym)


def test_a_hosted_recovery_is_forked_here_and_its_entry_reaches_the_server(
    machine: Path, database_url: str, hosted_server: str
) -> None:
    pseudonym = f"hosted-forker-{uuid.uuid4().hex[:8]}"
    with psycopg.connect(database_url) as conn:
        key = create_key(conn, pseudonym, admin=False)
    save_server(hosted_server, key)
    session = str(uuid.uuid4())

    with remote_client(hosted_server, key) as client:
        task_id = recover_and_stop(RemoteBackend(client), session, machine)

    assert_captured(database_url, task_id, session, pseudonym)
