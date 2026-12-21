"""Push before actions: installs, builds and edits to anchored files (MIT-952)."""

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb
from starlette.testclient import TestClient

import factories
from commons.domain.commands import MAX_KEY_LENGTH, PlannedInstall, planned_install
from commons.domain.injection import Cue, InjectionConfig, injection_config
from commons.domain.search import SearchHit
from commons.service import hook_client, injection
from commons.service.keys import create_key
from commons.store.connection import Connection
from commons.store.reporters import find_reporter
from commons.store.search import anchored_hits
from commons.web.app import build_app
from hook_env import HookEnv


def unique(prefix: str) -> str:
    return f"{prefix}{uuid.uuid4().hex[:8]}"


# ---------------------------------------------------------------- command parsing


@pytest.mark.parametrize(
    ("command", "packages"),
    [
        ("pip install requests", {"requests": ""}),
        ('pip3 install "Requests[socks]==2.31.0" -U', {"requests": "2.31.0"}),
        ("uv add x==1.2", {"x": "1.2"}),
        ("uv add 'pydantic>=2,<3' --group dev", {"pydantic": ">=2,<3"}),
        ("uv pip install -e . ruff", {"ruff": ""}),
        ("python -m pip install -r requirements.txt", {}),
        ("npm install lodash@4.17.21 -w packages/app", {"lodash": "4.17.21"}),
        ("npm i -D @types/node@20 --workspace=web", {"@types/node": "20"}),
        ("npm install @scope/kit", {"@scope/kit": ""}),
        ("pnpm add -w zod", {"zod": ""}),
        ("npm install -E react@18", {"react": "18"}),
        ("yarn add -E react", {"react": ""}),
        ("bun add -E react", {"react": ""}),
        ("pnpm -r add zod", {"zod": ""}),
        ("pnpm add -r lodash", {"lodash": ""}),
        ("pnpm --filter web add react@18", {"react": "18"}),
        ("yarn workspace web add left-pad", {"left-pad": ""}),
        ("cargo add serde@1.0 --features derive", {"serde": "1.0"}),
        ("go get golang.org/x/tools@v0.24.0", {"golang.org/x/tools": "v0.24.0"}),
        ("sudo apt-get install -y libpq-dev", {"libpq-dev": ""}),
        ("poetry add httpx", {"httpx": ""}),
        ("npm install", {}),
        ("npm install vitest && npm test", {"vitest": ""}),
    ],
)
def test_an_install_names_its_packages_and_requested_versions(
    command: str, packages: dict[str, str]
) -> None:
    planned = planned_install(command)
    assert planned is not None
    assert planned.packages == packages


@pytest.mark.parametrize(
    ("command", "key"),
    [
        ("cd /Users/z/app && NODE_ENV=prod npm run build 2>&1 | tail -50", "npm run build"),
        ("cargo build --release", "cargo build --release"),
        ("make", "make"),
        ("make -j4 all", "make -j4 all"),
        ("uv sync --frozen", "uv sync --frozen"),
        ("docker build -t app .", "docker build -t app ."),
        ("npm ci", "npm ci"),
        ("go build ./...", "go build ./..."),
    ],
)
def test_a_build_is_cued_by_its_command_key(command: str, key: str) -> None:
    assert planned_install(command) == PlannedInstall(key, {})


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q",
        "make test",
        "ls node_modules",
        'git commit -m "pip install x"',
        "echo npm install",
        "cat Makefile",
        "pip list",
        "",
    ],
)
def test_other_commands_are_neither(command: str) -> None:
    assert planned_install(command) is None


def test_the_key_names_project_paths_relative_to_it() -> None:
    planned = planned_install("pip install /home/z/app/dist/x.whl", "/home/z/app")
    assert planned == PlannedInstall("pip install dist/x.whl", {})


# ---------------------------------------------------------------- the hook


class Session:
    """One Claude Code session's PreToolUse hook against the committed test database.

    Entries are committed and seen by every later test, so their anchors are unique names.
    """

    def __init__(self, env: HookEnv, url: str, project: Path) -> None:
        self.env = env
        self.url = url
        self.project = project
        self.session_id = str(uuid.uuid4())
        output = env.run("session-start", {"session_id": self.session_id})
        assert output is not None
        context = output["hookSpecificOutput"]["additionalContext"]
        self.task_id = context.split("task_id for this session: ")[1].split(".", 1)[0]

    def entry(
        self, anchors: list[dict[str, str | None]], libraries: dict[str, str] | None = None
    ) -> uuid.UUID:
        environment = {"language": "python 3.12", "libraries": libraries or {}}
        with psycopg.connect(self.url) as conn:
            reporter = find_reporter(conn, self.env.pseudonym)
            assert reporter is not None
            # Reviewed, so these committed entries stay out of other tests' review queue.
            return factories.entry(
                conn,
                reporter,
                anchors=Jsonb(anchors),
                environment=environment,
                human_reviewed=True,
            )

    def before(self, tool: str, tool_input: dict[str, Any]) -> str | None:
        payload = {
            "session_id": self.session_id,
            "tool_name": tool,
            "tool_input": tool_input,
            "cwd": str(self.project),
        }
        output = self.env.run("pre-tool-use", payload)
        if output is None:
            return None
        assert set(output) == {"hookSpecificOutput"}  # never a decision: context only
        assert set(output["hookSpecificOutput"]) == {"hookEventName", "additionalContext"}
        assert output["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
        text: str = output["hookSpecificOutput"]["additionalContext"]
        return text

    def pushed(self) -> list[tuple[Any, ...]]:
        with psycopg.connect(self.url) as conn:
            return conn.execute(
                "SELECT entry_id, path FROM retrievals WHERE task_id = %s ORDER BY created_at",
                (self.task_id,),
            ).fetchall()


@pytest.fixture
def session(database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    env = HookEnv(database_url, tmp_path, monkeypatch)
    env.init()
    config = json.loads(env.config_path.read_text(encoding="utf-8"))
    config["injection"]["edit"] = {"enabled": True}  # off by default (note section 14)
    env.config_path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.delenv("CLAUDE_PROJECT_DIR", raising=False)
    project = tmp_path / "repo"
    project.mkdir()
    return Session(env, database_url, project)


def test_an_install_pushes_gotchas_for_its_package_once_per_session(session: Session) -> None:
    package = unique("pkg")
    anchored = session.entry([{"kind": "package", "value": package, "range": None}])
    library = session.entry([], {package: "1.4"})

    context = session.before("Bash", {"command": f"cd {session.project} && uv add {package}"})

    assert context is not None
    assert str(anchored) in context
    assert str(library) in context
    assert sorted(session.pushed()) == sorted([(anchored, "install"), (library, "install")])
    assert session.before("Bash", {"command": f"pip install {package}"}) is None


def test_an_install_on_another_major_than_the_entry_is_quieter(session: Session) -> None:
    package = unique("pkg")
    entry_id = session.entry([], {package: "1.4"})

    assert session.before("Bash", {"command": f"uv add {package}==2.0"}) is None
    context = session.before("Bash", {"command": f"uv add {package}==1.4.2"})

    assert context is not None
    assert str(entry_id) in context


def test_a_build_pushes_entries_anchored_to_that_command(session: Session) -> None:
    target = unique("target")
    entry_id = session.entry([{"kind": "command", "value": f"make {target}"}])

    context = session.before("Bash", {"command": f"make {target} 2>&1 | tail -20"})

    assert context is not None
    assert str(entry_id) in context
    assert session.pushed() == [(entry_id, "install")]


def test_commands_that_are_not_installs_or_builds_send_nothing(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[object] = []
    monkeypatch.setattr(hook_client.LocalBackend, "inject", lambda _s, _id, cue: asked.append(cue))

    assert session.before("Bash", {"command": "pytest -q"}) is None
    assert session.before("Read", {"file_path": "/etc/hosts"}) is None

    assert asked == []


def test_a_long_builds_cue_is_scrubbed_before_it_is_cut(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(
        hook_client.LocalBackend, "inject", lambda _s, _id, cue: sent.append(cue.query)
    )
    # The token starts just before the key's cut: cut first, its prefix would escape scrub().
    command = "docker build " + "--build-arg A=b " * 29 + "--build-arg X=ghp_" + "a" * 36 + " ."

    session.before("Bash", {"command": command})

    [query] = sent
    assert len(query) <= MAX_KEY_LENGTH
    assert "ghp_" not in query


def test_an_edit_pushes_entries_anchored_to_the_file(session: Session) -> None:
    name = unique("conf") + ".ini"
    nested = session.entry([{"kind": "file", "value": f"server/{name}"}])
    anywhere = session.entry([{"kind": "file", "value": name}])
    elsewhere = session.entry([{"kind": "file", "value": f"other/{name}"}])

    context = session.before("Edit", {"file_path": str(session.project / "server" / name)})

    assert context is not None
    assert str(nested) in context
    assert str(anywhere) in context
    assert str(elsewhere) not in context
    assert sorted(session.pushed()) == sorted([(nested, "edit"), (anywhere, "edit")])


def test_a_very_long_edit_path_sends_a_bounded_number_of_suffixes(
    db: psycopg.Connection, reporter: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = unique("conf") + ".ini"
    entry_id = factories.entry(db, reporter, anchors=Jsonb([{"kind": "file", "value": name}]))
    sent: list[list[str]] = []

    def spy(conn: Connection, libraries: dict[str, object], files: list[str]) -> list[SearchHit]:
        sent.append(files)
        return anchored_hits(conn, libraries, files=files)

    monkeypatch.setattr(injection, "anchored_hits", spy)
    path = "a/" * 10_000 + f"server/{name}"

    config = injection_config({"holdout_rate": 0, "edit": {"enabled": True}})
    shown = injection.decide_injection(db, uuid.uuid4(), Cue("edit", path), config)

    assert shown is not None
    assert shown.entry_ids == (entry_id,)
    [files] = sent
    assert len(files) == injection.MAX_EDIT_PATH_PARTS
    assert files[-2:] == [f"server/{name}", name]


def test_a_file_outside_the_project_is_matched_by_its_name_only(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(
        hook_client.LocalBackend, "inject", lambda _s, _id, cue: sent.append(cue.query)
    )

    session.before("Write", {"file_path": "/home/someone/.zshrc", "content": "x"})
    session.before("MultiEdit", {"file_path": str(session.project / "a" / "b.toml")})
    # Normalized before the project check, so `..` can't climb out of it (MIT-994).
    session.before("Edit", {"file_path": f"{session.project}/../../Users/name/secret.txt"})
    session.before("Edit", {"file_path": "../../Users/name/notes.md"})
    session.before("Edit", {"file_path": f"{session.project}/a/../c.toml"})

    assert sent == [".zshrc", "a/b.toml", "secret.txt", "notes.md", "c.toml"]


def test_the_cue_carries_the_repos_declared_versions(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    (session.project / "package.json").write_text(
        json.dumps({"dependencies": {"react": "^18.2.0"}}), encoding="utf-8"
    )
    cues: list[Cue] = []
    monkeypatch.setattr(hook_client.LocalBackend, "inject", lambda _s, _id, cue: cues.append(cue))

    session.before("Edit", {"file_path": str(session.project / "vite.config.ts")})

    [cue] = cues
    assert cue.environment == {"libraries": {"react": "^18.2.0"}}


def test_install_and_edit_push_less_readily_than_a_failure() -> None:
    paths = InjectionConfig().paths
    assert paths["install"].min_score > paths["failure"].min_score
    assert paths["edit"].min_score > paths["failure"].min_score
    assert paths["install"].enabled
    assert not paths["edit"].enabled  # on only when the config turns it on


@pytest.mark.parametrize("enabled", [True, False])
def test_a_hosted_clients_config_turns_the_edit_path_on(
    db: psycopg.Connection, *, enabled: bool
) -> None:
    @contextmanager
    def test_connection() -> Iterator[Connection]:
        yield db

    pseudonym = unique("hosted-edit-")
    key = create_key(db, pseudonym, admin=False)
    reporter = find_reporter(db, pseudonym)
    assert reporter is not None
    name = unique("conf") + ".ini"
    entry_id = factories.entry(db, reporter, anchors=Jsonb([{"kind": "file", "value": name}]))
    http = TestClient(
        build_app(test_connection, hosted=True), headers={"authorization": f"Bearer {key}"}
    )
    session_id = str(uuid.uuid4())
    task_id = http.post("/api/hooks/session-start", json={"session_id": session_id}).json()[
        "task_id"
    ]
    inject: dict[str, Any] = {"session_id": session_id, "path": "edit", "query": name}
    if enabled:
        inject["injection"] = {"edit": {"enabled": True}}

    assert http.post("/api/hooks/inject", json=inject).status_code == 200

    pushed = db.execute(
        "SELECT entry_id FROM retrievals WHERE task_id = %s AND path = 'edit'", (task_id,)
    ).fetchall()
    assert pushed == ([(entry_id,)] if enabled else [])
