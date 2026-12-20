"""Deletion (decision 2026-12-19-MIT-968-deletion): erased text is unreachable, aggregates stay."""

import base64
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
import pytest
from fastmcp import FastMCP
from psycopg import sql
from psycopg.conninfo import make_conninfo
from starlette.testclient import TestClient

import factories
from commons.cli.main import main
from commons.domain.search import SearchRequest
from commons.service import contributors, deletions, duplicates, ranking, reviews, search
from commons.service import status as status_service
from commons.service.hook_client import RemoteBackend
from commons.service.identity import acting_as
from commons.service.keys import issue_key
from commons.store import insights
from commons.store.connection import Connection
from commons.store.migrate import apply_migrations
from commons.store.reporters import find_reporter, upsert_reporter
from commons.store.trust import contributor_histories
from commons.web.app import build_app
from conftest import ADMIN_URL
from mcp_client import call

ORIGIN = "https://commons.example"
WORD = "zorblequux"  # a word no other test's entry has


def plant(db: psycopg.Connection, reporter: uuid.UUID, **fields: object) -> uuid.UUID:
    """An approved entry with text in every field deletion must reach."""
    values: dict[str, object] = {
        "symptom": f"{WORD} fails at acme-internal build",
        "cause": f"{WORD} cause naming acme.corp",
        "fix": f"Pin {WORD}-acme to 1.2",
        "repro": "secret repro",
        "aliases": [f"{WORD} alias"],
        "environment": {
            "language": "python 3.12.4",
            "libraries": {"acme-internal": "7.1"},
            "tool": "acme-cli 2",
        },
        "domains": ["python", "build"],
    }
    entry_id = factories.entry(db, reporter, "claude-opus-5-5", **(values | fields))
    db.execute(
        "INSERT INTO reviews (entry_id, reviewed_by, decision, reason, source) "
        "VALUES (%s, %s, 'approve', 'mentions acme.corp', 'human')",
        (entry_id, reporter),
    )
    return entry_id


def leftovers(db: psycopg.Connection, entry_id: uuid.UUID) -> list[object]:
    """Every text the entry had, wherever it was kept, that still contains the planted word."""
    row = db.execute(
        "SELECT concat_ws(' ', e.symptom, e.cause, e.fix, e.repro, e.environment::text, "
        "array_to_string(e.aliases, ' '), "
        "(SELECT string_agg(concat_ws(' ', v.symptom, v.cause, v.fix, v.repro, v.reason, "
        "v.environment::text), ' ') FROM entry_revisions v WHERE v.entry_id = e.id), "
        "(SELECT string_agg(r.reason, ' ') FROM reviews r WHERE r.entry_id = e.id)) "
        "FROM entries e WHERE e.id = %s",
        (entry_id,),
    ).fetchone()
    assert row
    text = str(row[0])
    return [word for word in (WORD, "acme", "secret") if word in text]


@pytest.fixture
def hosted(db: psycopg.Connection) -> TestClient:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    return TestClient(build_app(test_connection, hosted=True), base_url=ORIGIN)


def basic(key: str) -> dict[str, str]:
    return {"authorization": "Basic " + base64.b64encode(f"x:{key}".encode()).decode()}


def test_deleted_text_is_gone_from_every_reader_and_aggregates_stay(
    db: psycopg.Connection, server: FastMCP, reporter: uuid.UUID
) -> None:
    entry_id = plant(db, reporter)
    other = upsert_reporter(db, f"user-{uuid.uuid4().hex[:6]}", "entry")
    factories.outcome(db, entry_id, other)
    request = SearchRequest(WORD, uuid.uuid4(), None, 5)
    assert [hit.entry_id for hit in search.preview(db, request)] == [entry_id]
    before = status_service.status(db)

    with acting_as(reporter):
        assert deletions.delete_mine(db, entry_id) == 1

    assert leftovers(db, entry_id) == []
    kept = db.execute(
        "SELECT domains, environment, status::text, deleted_at IS NOT NULL FROM entries "
        "WHERE id = %s",
        (entry_id,),
    ).fetchone()
    assert kept == (["python", "build"], {"language": "python 3.12"}, "approved", True)
    assert search.preview(db, request) == []
    found = call(server, "search", {"query": WORD, "task_id": str(uuid.uuid4()), "model": "m"})
    assert found["data"] == []
    assert insights.entry(db, entry_id) is None
    assert entry_id not in {
        e["id"] for e in insights.entries(db, status=None, query=None, order="newest")
    }
    with acting_as(reporter):
        assert contributors.my_entries(db) == []
    after = status_service.status(db)
    assert after.entries_by_status == before.entries_by_status
    assert (after.retrievals_30d, after.outcomes_30d) == (
        before.retrievals_30d,
        before.outcomes_30d,
    )
    logged = db.execute(
        "SELECT entry_ids FROM deletions WHERE %s = ANY(entry_ids)", (entry_id,)
    ).fetchall()
    assert logged == [([entry_id],)]


def test_a_deleted_entry_leaves_the_queue_ranking_and_trust(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    waiting = plant(db, reporter, status="pending")
    approved = plant(db, reporter, symptom=f"{WORD} second")
    factories.outcome(db, approved, reporter)
    queue = {e.entry_id for e in reviews.pending(db)}
    assert waiting in queue

    with acting_as(reporter):
        assert deletions.delete_mine(db, None) == 2
    ranking.rank(db)

    assert waiting not in {e.entry_id for e in reviews.pending(db)}
    snapshots = db.execute(
        "SELECT count(*) FROM ranking_snapshots WHERE entry_id = %s", (approved,)
    ).fetchone()
    assert snapshots == (0,)
    history = contributor_histories(db)[reporter]
    assert (history.approved, history.proposed) == (0, 2)


def test_failing_outcomes_do_not_reopen_a_deleted_entry(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    entry_id = factories.entry(db, reporter, symptom=f"{WORD} third", human_reviewed=True)
    others = [upsert_reporter(db, f"obs-{uuid.uuid4().hex[:6]}", "entry") for _ in range(2)]
    for result, by in [("tests_failed", 0), ("error_persisted", 1), ("tests_failed", 0)]:
        outcome_id = factories.outcome(db, entry_id, others[by], result)
        db.execute(
            'UPDATE outcomes SET evidence = \'{"outcome_source": "hook"}\' WHERE id = %s',
            (outcome_id,),
        )

    with acting_as(reporter):
        assert deletions.delete_mine(db, entry_id) == 1
    ranking.rank(db)

    row = db.execute("SELECT status::text FROM entries WHERE id = %s", (entry_id,)).fetchone()
    assert row == ("approved",)
    reopened = db.execute(
        "SELECT count(*) FROM reviews WHERE entry_id = %s AND decision = 'reopen'", (entry_id,)
    ).fetchone()
    assert reopened == (0,)


def test_a_merged_duplicates_wording_leaves_the_canonical_entry(
    db: psycopg.Connection, reporter: uuid.UUID
) -> None:
    owner = upsert_reporter(db, f"owner-{uuid.uuid4().hex[:6]}", "entry")
    canonical = factories.entry(db, owner, symptom="build breaks on a pinned wheel")
    kept = factories.entry(db, owner, symptom="wheel pin breaks the build")
    duplicate = plant(db, reporter)
    with acting_as(reporter):
        duplicates.merge(db, kept, canonical)
        duplicates.merge(db, duplicate, canonical)
    request = SearchRequest(WORD, uuid.uuid4(), None, 5)
    assert [hit.entry_id for hit in search.preview(db, request)] == [canonical]

    with acting_as(reporter):
        assert deletions.delete_mine(db, duplicate) == 1

    aliases = db.execute("SELECT aliases FROM entries WHERE id = %s", (canonical,)).fetchone()
    assert aliases == (["wheel pin breaks the build"],)
    assert search.preview(db, request) == []


def test_you_can_delete_only_your_own_entries(db: psycopg.Connection, reporter: uuid.UUID) -> None:
    stranger = upsert_reporter(db, f"stranger-{uuid.uuid4().hex[:6]}", "entry")
    theirs = plant(db, stranger)

    with acting_as(reporter), pytest.raises(LookupError, match="no entry"):
        deletions.delete_mine(db, theirs)

    assert leftovers(db, theirs) != []


def test_the_dashboard_mine_page_deletes_the_callers_entry(
    hosted: TestClient, db: psycopg.Connection
) -> None:
    key = issue_key(db, "erin-delete", "agent").key
    erin = find_reporter(db, "erin-delete")
    assert erin
    entry_id = plant(db, erin)
    page = hosted.get("/mine", headers=basic(key))
    assert 'action="/mine/delete"' in page.text

    done = hosted.post(
        "/mine/delete",
        data={"entry_id": str(entry_id)},
        headers={**basic(key), "origin": ORIGIN, "referer": f"{ORIGIN}/mine"},
        follow_redirects=False,
    )

    assert done.status_code == 303
    assert "Deleted+1" in done.headers["location"]
    assert leftovers(db, entry_id) == []
    assert WORD not in hosted.get("/mine", headers=basic(key)).text
    admin = issue_key(db, "admin-delete", "admin").key
    assert hosted.get(f"/entries/{entry_id}", headers=basic(admin)).status_code == 404
    assert WORD not in hosted.get("/entries", headers=basic(admin)).text


def test_delete_mine_over_the_hook_api(hosted: TestClient, db: psycopg.Connection) -> None:
    key = issue_key(db, "frank-delete", "agent").key
    frank = find_reporter(db, "frank-delete")
    assert frank
    entry_id = plant(db, frank)
    backend = RemoteBackend(TestClient(hosted.app, headers={"authorization": f"Bearer {key}"}))

    with pytest.raises(ValueError, match="no entry"):
        backend.delete_mine(uuid.uuid4())
    assert backend.delete_mine(None) == 1

    assert leftovers(db, entry_id) == []


@pytest.fixture
def cli_on_db(db: psycopg.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    @contextmanager
    def test_connection() -> Iterator[psycopg.Connection]:
        yield db

    monkeypatch.setattr("commons.cli.main.connect", test_connection)


@pytest.mark.usefixtures("cli_on_db")
def test_the_cli_deletes_yours_and_an_admin_deletes_a_reporters(
    db: psycopg.Connection, reporter: uuid.UUID, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = plant(db, reporter)
    company = upsert_reporter(db, f"acme-{uuid.uuid4().hex[:6]}", "entry")
    theirs = [plant(db, company), plant(db, company, status="pending")]
    admin = upsert_reporter(db, f"admin-{uuid.uuid4().hex[:6]}", "entry")

    assert main(["delete-mine", "--entry", str(mine)]) == 0
    pseudonym = db.execute("SELECT pseudonym FROM reporters WHERE id = %s", (company,)).fetchone()
    by = db.execute("SELECT pseudonym FROM reporters WHERE id = %s", (admin,)).fetchone()
    assert pseudonym
    assert by
    assert main(["admin", "delete-reporter", pseudonym[0], "--by", by[0]]) == 0

    out = capsys.readouterr().out
    assert "deleted 1 entr(ies): their text is gone for good" in out
    assert f"deleted 2 entr(ies) of {pseudonym[0]}" in out
    assert [leftovers(db, e) for e in (mine, *theirs)] == [[], [], []]
    requested = db.execute(
        "SELECT requested_by FROM deletions WHERE %s = ANY(entry_ids)", (theirs[0],)
    ).fetchone()
    assert requested == (by[0],)


@pytest.fixture
def restored(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A second migrated database, standing in for a restored backup; the CLI points at it."""
    name = f"commons_restored_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        url = make_conninfo(ADMIN_URL, dbname=name)
        with psycopg.connect(url) as conn:
            apply_migrations(conn)
        monkeypatch.setenv("COMMONS_DATABASE_URL", url)
        yield url
    finally:
        with psycopg.connect(ADMIN_URL, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def test_a_restored_backup_gets_the_deletions_made_since(
    database_url: str, restored: str, capsys: pytest.CaptureFixture[str]
) -> None:
    pseudonym = f"restore-{uuid.uuid4().hex[:6]}"
    with psycopg.connect(database_url) as live, psycopg.connect(restored) as backup:
        entry_id = plant(live, upsert_reporter(live, pseudonym, "entry"))
        # The backup was taken before the deletion: same entry, text intact.
        plant(backup, upsert_reporter(backup, pseudonym, "entry"), id=entry_id)
        with acting_as(upsert_reporter(live, pseudonym, "entry")):
            deletions.delete_mine(live, entry_id)

    assert main(["admin", "replay-deletions", "--from", database_url]) == 0
    assert main(["admin", "replay-deletions", "--from", database_url]) == 0

    out = capsys.readouterr().out
    assert out.count("entr(ies) erased here") == 2
    assert "re-applied deletions: 0 entr(ies) erased here" in out.splitlines()[1]
    with psycopg.connect(restored) as backup:
        assert leftovers(backup, entry_id) == []
        logged = backup.execute(
            "SELECT count(*) FROM deletions WHERE %s = ANY(entry_ids)", (entry_id,)
        ).fetchone()
        assert logged == (1,)
