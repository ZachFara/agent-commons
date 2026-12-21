"""A hosted store's own injection config: the operator sets it, clients narrow it (MIT-1039)."""

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb
from starlette.testclient import TestClient

import factories
from commons.cli.main import main
from commons.domain.errors import InvalidInputError
from commons.domain.injection import InjectionConfig, injection_config
from commons.service import injection
from commons.service.identity import acting_as
from commons.service.keys import create_key
from commons.store.connection import Connection
from commons.store.reporters import find_reporter
from commons.web.app import build_app

EDIT_ON: dict[str, object] = {"edit": {"enabled": True}}


def unique(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:8]}"


class Hosted:
    """One reporter's hook client against a hosted app on the test's connection."""

    def __init__(self, db: psycopg.Connection) -> None:
        @contextmanager
        def test_connection() -> Iterator[Connection]:
            yield db

        self.db = db
        self.pseudonym = unique("hosted-injection-")
        key = create_key(db, self.pseudonym, admin=False)
        found = find_reporter(db, self.pseudonym)
        assert found is not None
        self.reporter = found
        self.http = TestClient(
            build_app(test_connection, hosted=True), headers={"authorization": f"Bearer {key}"}
        )

    def edit_pushes(self, client: dict[str, Any] | None) -> list[uuid.UUID]:
        """Push before an edit to a file one entry is anchored to; return what was pushed."""
        name = unique("conf") + ".ini"
        entry_id = factories.entry(
            self.db, self.reporter, anchors=Jsonb([{"kind": "file", "value": name}])
        )
        session_id = str(uuid.uuid4())
        started = self.http.post("/api/hooks/session-start", json={"session_id": session_id})
        task_id = started.json()["task_id"]
        body: dict[str, Any] = {"session_id": session_id, "path": "edit", "query": name}
        if client is not None:
            body["injection"] = client
        assert self.http.post("/api/hooks/inject", json=body).status_code == 200
        # a held-out push is logged too (injected = false), so the holdout can't hide one
        rows = self.db.execute(
            "SELECT entry_id FROM retrievals WHERE task_id = %s AND path = 'edit'", (task_id,)
        ).fetchall()
        assert {e for (e,) in rows} <= {entry_id}
        return [e for (e,) in rows]


@pytest.mark.parametrize(
    ("store", "client", "pushed"),
    [
        (None, EDIT_ON, False),  # the defaults: edit is off, and a client can't turn it on
        (EDIT_ON, EDIT_ON, True),  # the operator allows it and the client turns it on
        (EDIT_ON, None, True),  # a client that sends no config gets the store's
        (EDIT_ON, {"edit": {"enabled": False}}, False),  # a client may narrow it
        # a client can't loosen it: the store's min_score of 1 stays
        ({"edit": {"enabled": True, "min_score": 1}}, {"edit": {"min_score": 0}}, False),
    ],
)
def test_the_store_decides_what_a_hosted_client_may_turn_on(
    db: psycopg.Connection,
    store: dict[str, Any] | None,
    client: dict[str, Any] | None,
    *,
    pushed: bool,
) -> None:
    hosted = Hosted(db)
    if store is not None:
        injection.configure_store_injection(db, None, store)

    assert bool(hosted.edit_pushes(client)) == pushed


def test_a_reporters_settings_apply_to_that_reporter_only(db: psycopg.Connection) -> None:
    allowed, other = Hosted(db), Hosted(db)
    injection.configure_store_injection(db, allowed.pseudonym, EDIT_ON)

    assert allowed.edit_pushes(EDIT_ON)
    assert not other.edit_pushes(EDIT_ON)


def test_a_reporters_keys_replace_the_deployments(db: psycopg.Connection) -> None:
    hosted = Hosted(db)
    injection.configure_store_injection(db, None, {**EDIT_ON, "session_token_budget": 800})
    injection.configure_store_injection(db, hosted.pseudonym, {"edit": {"enabled": False}})

    with acting_as(hosted.reporter):
        config = injection.store_injection(db)

    assert not config.paths["edit"].enabled
    assert config.session_token_budget == 800


def test_with_nothing_set_the_store_runs_the_defaults(db: psycopg.Connection) -> None:
    hosted = Hosted(db)
    injection.configure_store_injection(db, None, None)

    with acting_as(hosted.reporter):
        assert injection.store_injection(db) == InjectionConfig()


def test_the_holdout_stays_on_whatever_the_operator_sets(db: psycopg.Connection) -> None:
    hosted = Hosted(db)
    injection.configure_store_injection(db, None, {"holdout_rate": 0})

    with acting_as(hosted.reporter):
        assert injection.store_injection(db).holdout_rate == InjectionConfig().holdout_rate


@pytest.mark.parametrize(
    "bad", [{"edits": {"enabled": True}}, {"edit": {"enabled": "yes"}}, {"holdout_rate": 0.5}]
)
def test_a_setting_a_push_would_refuse_is_never_stored(
    db: psycopg.Connection, bad: dict[str, Any]
) -> None:
    with pytest.raises(InvalidInputError):
        injection.configure_store_injection(db, None, bad)

    assert injection.stored_store_injection(db, None) is None


def test_a_client_config_reads_over_the_given_default() -> None:
    store = injection_config({"session_token_budget": 800, **EDIT_ON})

    client = injection_config({"failure": {"enabled": False}}, default=store)

    assert client.session_token_budget == 800
    assert client.paths["edit"].enabled
    assert not client.paths["failure"].enabled


@pytest.fixture
def cli_on_db(db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def test_connection() -> Iterator[psycopg.Connection]:
        yield db

    monkeypatch.setattr("commons.cli.main.connect", test_connection)


@pytest.mark.usefixtures("cli_on_db")
def test_the_operator_sets_shows_and_clears_it_from_the_command_line(
    db: psycopg.Connection, capsys: pytest.CaptureFixture[str]
) -> None:
    hosted = Hosted(db)
    setting = json.dumps(EDIT_ON)

    assert main(["admin", "injection", "--reporter", hosted.pseudonym, "--set", setting]) == 0
    assert main(["admin", "injection", "--reporter", hosted.pseudonym]) == 0
    assert main(["admin", "injection", "--reporter", hosted.pseudonym, "--clear"]) == 0

    assert capsys.readouterr().out.splitlines() == [setting, setting, "{}"]
    assert injection.stored_store_injection(db, hosted.pseudonym) is None


@pytest.mark.usefixtures("cli_on_db")
@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        (["--set", "{not json"], "--set must be a JSON object"),
        (["--set", "[1]"], "--set must be a JSON object"),
        (["--set", '{"edits": {}}'], "unknown settings: edits"),
        (["--reporter", "nobody-by-this-name", "--clear"], "No reporter"),
    ],
)
def test_the_command_refuses_bad_settings(
    capsys: pytest.CaptureFixture[str], arguments: list[str], error: str
) -> None:
    assert main(["admin", "injection", *arguments]) == 1

    assert error in capsys.readouterr().err
