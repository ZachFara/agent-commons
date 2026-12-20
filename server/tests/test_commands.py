"""Normalized command keys (MIT-942): retries of the same check share a key, others don't."""

import time

import pytest

from commons.domain.commands import MAX_KEY_LENGTH, UNPARSED, command_key

PROJECT = "/Users/z/app"

KEYS: list[tuple[str, str]] = [
    # The ticket's example: cd, an env assignment, 2>&1 and a pipe into tail all go.
    ("cd /Users/z/app && NODE_ENV=test npm run build 2>&1 | tail -50", "npm run build"),
    # pytest: files, node ids, runners and output flags.
    ("pytest tests/a.py -x", "pytest tests/a.py -x"),
    ("pytest tests/a.py -x -q", "pytest tests/a.py -x"),
    (
        "uv run pytest tests/test_x.py::test_one -q 2>&1 | tail -20",
        "pytest tests/test_x.py::test_one",
    ),
    (
        "python -m pytest /Users/z/app/tests/test_x.py::TestA::test_b -vv --tb=short",
        "pytest tests/test_x.py::TestA::test_b",
    ),
    ("python3.12 -m pytest -k 'auth or login'", "pytest -k <str:f625cc34>"),
    (".venv/bin/pytest server/tests/test_cli.py --color=yes", "pytest server/tests/test_cli.py"),
    ("cd server && uv run --no-sync pytest -q", "pytest"),
    ("pytest && echo done", "pytest"),
    ("cat > notes.txt <<'EOF'\nhello world\nEOF\nuv run pytest -q", "pytest"),
    # npm, pnpm, yarn, bun, npx.
    ("npm test", "npm test"),
    ("npm install && npm test", "npm test"),
    ("npm run lint -- --fix", "npm run lint -- --fix"),
    ("CI=1 pnpm --filter web test 2>&1 | tail -30", "pnpm --filter web test"),
    ("yarn workspace web build", "yarn workspace web build"),
    ("npx jest src/auth.test.ts --silent", "jest src/auth.test.ts"),
    ("npx vitest run src/a.test.ts | grep -v PASS", "vitest run src/a.test.ts"),
    ("bun run dev --port 5173", "bun run dev --port <port>"),
    # cargo, go, make.
    ("timeout 120 cargo test -p mycrate --color=always", "cargo test -p mycrate"),
    (
        "RUST_BACKTRACE=1 cargo test parser::tests::nested -- --nocapture",
        "cargo test parser::tests::nested -- --nocapture",
    ),
    ("cargo build --release 2>&1 | head -40", "cargo build --release"),
    ("go test ./pkg/... -run TestFoo -v", "go test ./pkg/... -run TestFoo"),
    ("go build ./cmd/server", "go build ./cmd/server"),
    ("make -C /Users/z/app/server test", "make -C server test"),
    ("make -C /opt/other build", "make -C <path> build"),
    ("rm -rf $TMPDIR/build && make test", "make test"),
    # docker.
    ("sudo -u root docker run -p 8080:80 nginx:1.25", "docker run -p <port>:<port> nginx:1.25"),
    ("docker logs 3f2a9c1b-1234-4abc-9def-0123456789ab", "docker logs <uuid>"),
    (
        "docker compose -f /Users/z/app/db/compose.yml up -d",
        "docker compose -f db/compose.yml up -d",
    ),
    ("docker exec 4f2a9c1b7e3d psql -c 'select 1'", "docker exec <hash> psql -c <str:822ae07d>"),
    # uv and pip.
    ("uv sync --all-extras", "uv sync --all-extras"),
    ("uv add 'httpx>=0.27'", "uv add httpx>=0.27"),
    ("pip install -q requests==2.32.3", "pip install requests==2.32.3"),
    ("nice -n 10 pip3 install -r requirements.txt", "pip install -r requirements.txt"),
    # git.
    ("git commit -m 'fix the thing'", "git commit -m <str:995f01a9>"),
    ("git show 4f2a9c1b7e3d", "git show <hash>"),
    ("git log --oneline -20", "git log --oneline -20"),
    ("git -C /Users/z/other status", "git -C <path> status"),
    # curl with ports.
    ("curl -s http://localhost:8000/health", "curl -s http://localhost:<port>/health"),
    ("curl -sS 127.0.0.1:5173/api/users | jq .", "curl -sS 127.0.0.1:<port>/api/users"),
    # Temp paths, timestamps, quoted code.
    ("ls /tmp/pytest-of-z/abc", "ls <tmp>"),
    ("ls /private/var/folders/xy/T/tmp1 -la", "ls <tmp> -la"),
    ("journalctl --since 2026-12-19T10:00:00Z", "journalctl --since <time>"),
    ("python scripts/report.py --at 1766140800", "python scripts/report.py --at <time>"),
    ("python -c 'import sys; print(sys.version)'", "python -c <str:bb8af111>"),
    ("uvicorn app:main --port=8002", "uvicorn app:main --port=<port>"),
    ("ls ~/projects/x", "ls <path>"),
    # Nothing but plumbing: the last command stays; a quote that never closes has no key.
    ("cat x.log | grep ERROR", "cat x.log"),
    ("cd /Users/z/app", "cd ."),
    ("echo 'unbalanced", UNPARSED),
]


@pytest.mark.parametrize(("command", "key"), KEYS)
def test_command_key(command: str, key: str) -> None:
    assert command_key(command, PROJECT) == key


def test_there_are_at_least_forty_cases() -> None:
    assert len(KEYS) >= 40


SAME = [
    ("pytest tests/a.py -x", "pytest tests/a.py -x -q"),
    ("uv run pytest tests/a.py", "cd /Users/z/app && pytest tests/a.py 2>&1 | tail -5"),
    ("curl localhost:3000/health", "curl localhost:8000/health"),
    ("npm run build", "NODE_ENV=production npm run build | tee build.log"),
    ("cargo test --color=never", "timeout 60 cargo test"),
    ("git show 0a1b2c3d", "git show 9f8e7d6c5b"),
]
DIFFERENT = [
    ("pytest tests/a.py", "pytest tests/b.py"),
    ("pytest tests/a.py::test_x", "pytest tests/a.py::test_y"),
    ("npm run build", "npm run test"),
    ("make lint", "make test"),
    ("cargo test -p a", "cargo test -p b"),
    ("pip install foo", "pip install bar"),
    # Quoted targets stay apart: each becomes a digest of its own text.
    ("pytest -k 'auth or login'", "pytest -k 'not slow'"),
    ('jest -t "renders header"', 'jest -t "submits form"'),
    ('bash -c "pytest tests/a.py"', 'bash -c "pytest tests/b.py"'),
]


@pytest.mark.parametrize(("first", "second"), SAME)
def test_retries_of_one_check_share_a_key(first: str, second: str) -> None:
    assert command_key(first, PROJECT) == command_key(second, PROJECT)


@pytest.mark.parametrize(("first", "second"), DIFFERENT)
def test_different_checks_keep_different_keys(first: str, second: str) -> None:
    assert command_key(first, PROJECT) != command_key(second, PROJECT)


def test_a_configured_runner_is_the_main_command() -> None:
    """The key names the command whose result `is_test` and the exit code carry."""
    assert command_key("make check && git status") == "git status"
    assert command_key("make check && git status", extra_patterns=[r"make check"]) == "make check"


def test_without_a_project_every_absolute_path_is_a_placeholder() -> None:
    assert command_key("pytest /Users/z/app/tests/a.py") == "pytest <path>"


def test_a_key_is_bounded() -> None:
    assert len(command_key("echo " + "x" * 5000)) <= MAX_KEY_LENGTH


def test_a_thousand_keys_take_under_fifty_milliseconds() -> None:
    """Bash hooks run on every command; the key must stay cheap."""
    commands = [command for command, _ in KEYS]
    batch = (commands * (1000 // len(commands) + 1))[:1000]
    timings = []
    for _ in range(3):  # the best of three, so one GC pause or busy moment doesn't fail it
        start = time.perf_counter()
        for command in batch:
            command_key(command, PROJECT)
        timings.append(time.perf_counter() - start)
    assert min(timings) < 0.050
