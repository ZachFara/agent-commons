"""Normalized command keys (MIT-942): retries of the same check share a key, others don't."""

import hashlib
import time

import pytest

from commons.domain.commands import (
    KEY_VERSION,
    MAX_KEY_LENGTH,
    UNPARSED,
    check_exit_code,
    command_key,
    cut_words,
)
from commons.privacy.command_runs import shared_command_run
from commons.privacy.keyed import keyed_hash
from commons.privacy.redaction import scrub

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
    ("python3.12 -m pytest -k 'auth or login'", "pytest -k <str:12698a05>"),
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
    ("docker exec 4f2a9c1b7e3d psql -c 'select 1'", "docker exec <hash> psql -c <str:7859126b>"),
    # uv and pip.
    ("uv sync --all-extras", "uv sync --all-extras"),
    ("uv add 'httpx>=0.27'", "uv add httpx>=0.27"),
    ("pip install -q requests==2.32.3", "pip install requests==2.32.3"),
    ("nice -n 10 pip3 install -r requirements.txt", "pip install -r requirements.txt"),
    # git.
    ("git commit -m 'fix the thing'", "git commit -m <str:9ed50420>"),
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
    ("python -c 'import sys; print(sys.version)'", "python -c <str:1e790a33>"),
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
    both = "make check && npm run build"
    assert command_key(both) == "npm run build"
    assert command_key(both, extra_patterns=[r"make check"]) == "make check"


def test_without_a_project_every_absolute_path_is_a_placeholder() -> None:
    assert command_key("pytest /Users/z/app/tests/a.py") == "pytest <path>"


def test_a_key_is_bounded_after_it_is_scrubbed() -> None:
    """MIT-983: a token straddling the cut is redacted whole, never kept as a prefix."""
    token = "ghp_" + "t" * 36
    command = "pytest " + "a" * (MAX_KEY_LENGTH - 20) + " " + token
    key = command_key(command)
    assert len(cut_words(scrub(key), MAX_KEY_LENGTH)) <= MAX_KEY_LENGTH
    assert "ghp_" not in cut_words(scrub(key), MAX_KEY_LENGTH)
    assert "ghp_" in key[:MAX_KEY_LENGTH]  # cutting first would have kept the token's prefix
    run = {"key": key, "key_version": 2, "description": "x " * 999 + token}
    shared = shared_command_run(run, "full_trace", b"k")
    assert "ghp_" not in str(shared)


def test_cutting_drops_the_word_the_cut_splits() -> None:
    assert cut_words("pytest tests/a.py", 10) == "pytest"
    assert cut_words("pytest tests/a.py", 6) == "pytest"
    assert cut_words("pytest tests/a.py", 7) == "pytest"
    assert cut_words("pytest", 50) == "pytest"


# Credentials become placeholders before anything reads the key (MIT-983).
CREDENTIALS = [
    ("mysql -u root -phunter2 shop", "mysql -u root -p<secret> shop"),
    ("mysqldump -psecret shop", "mysqldump -p<secret> shop"),
    ("psql --password hunter2 shop", "psql --password <secret> shop"),
    ("psql --password='two words' shop", "psql --password=<secret> shop"),
    ("mytool --api-key abc123 run", "mytool --api-key <secret> run"),
    ("curl -u jdoe:hunter2 https://api.acme.dev/x", "curl -u <credentials> https://api.acme.dev/x"),
    ("curl --user=jdoe:hunter2 https://acme.dev", "curl --user=<credentials> https://acme.dev"),
    ("sshpass -p hunter2 ssh deploy@acme", "sshpass -p <secret> ssh deploy@acme"),
    ("sshpass -phunter2 ssh deploy@acme", "sshpass -p<secret> ssh deploy@acme"),
    ("PGPASSWORD=hunter2 psql shop", "psql shop"),
    ("docker run -e PGPASSWORD=hunter2 postgres", "docker run -e PGPASSWORD=<secret> postgres"),
    ("psql postgres://jdoe:hunter2@db:5432/shop", "psql postgres://<credentials>@db:<port>/shop"),
    ("git clone https://jdoe:tok@github.com/a/b", "git clone https://<credentials>@github.com/a/b"),
]


@pytest.mark.parametrize(("command", "key"), CREDENTIALS)
def test_credentials_become_placeholders(command: str, key: str) -> None:
    assert command_key(command, PROJECT) == key
    for secret in ("hunter2", "abc123", "two words", "jdoe:", ":tok"):
        assert secret not in command_key(command, PROJECT, secret=b"k")


def test_flags_that_take_no_credential_keep_their_values() -> None:
    assert command_key("mkdir -p build") == "mkdir -p build"
    assert command_key("git add -u src") == "git add -u src"
    assert command_key("git log --author=jdoe") == "git log --author=jdoe"


def test_a_quoted_secret_is_digested_with_this_installs_secret() -> None:
    """MIT-983: an unkeyed digest of a quoted password could be confirmed by hashing guesses."""
    command = "mytool login 'correct horse'"
    ours, theirs = command_key(command, secret=b"ours"), command_key(command, secret=b"theirs")
    assert ours != theirs
    assert ours == command_key(command, secret=b"ours")  # retries still share a key
    assert hashlib.sha256(b"correct horse").hexdigest()[:8] not in ours


@pytest.mark.parametrize("root", ["/", "/Users", "/home", "/Users/"])
def test_a_root_shallower_than_a_home_is_no_project(root: str) -> None:
    """MIT-983: relative to `/Users`, `/Users/jdoe/x` became `jdoe/x`, which no scrubber knew."""
    assert command_key("pytest /Users/jdoe/app/a.py", root) == "pytest <path>"
    assert command_key("pytest /home/jdoe/app/a.py", root) == "pytest <path>"


def test_a_home_directory_is_still_a_project() -> None:
    assert command_key("pytest /Users/jdoe/a.py", "/Users/jdoe") == "pytest a.py"


GATED = [
    ("npm run build", "npm run"),
    ("pytest tests/a.py", "pytest"),
    ("ssh db-prod uptime", "ssh"),  # a host is never kept as a subcommand
    ("psql shop", "psql"),
    ("git -C <path> status", "git"),
    ("make deploy-acme", "make"),
]


@pytest.mark.parametrize(("key", "kept"), GATED)
def test_outside_full_trace_a_key_keeps_its_program_and_a_keyed_hash(key: str, kept: str) -> None:
    run = {"key": key, "key_version": 2, "description": "d", "description_sha256": "0" * 64}
    shared = shared_command_run(run, "entry", b"k")
    assert shared == {"key": f"{kept} <args:{keyed_hash(key, b'k')[:16]}>", "key_version": 2}
    assert shared_command_run(shared, "entry", b"server") == shared  # client, then server


FORGED = [
    ("psql hunter2 <args:0123456789abcdef>", "psql"),  # psql has no subcommands
    ("git " + "a" * 60 + " <args:0123456789abcdef>", "git"),  # too long for a subcommand
    ("x" * 100 + " <args:0123456789abcdef>", ""),  # not program-shaped
    ("ghp_" + "t" * 36 + " <args:0123456789abcdef>", ""),  # a token, scrubbed away
]


@pytest.mark.parametrize(("key", "kept"), FORGED)
def test_a_key_only_shaped_like_a_gated_one_is_gated_again(key: str, kept: str) -> None:
    """MIT-983: two arbitrary words before `<args:...>` passed through untouched."""
    shared = shared_command_run({"key": key, "key_version": 2}, "entry", b"k")
    assert shared["key"] == " ".join([*kept.split(), f"<args:{keyed_hash(key, b'k')[:16]}>"])
    assert shared_command_run(shared, "entry", b"server") == shared


def test_full_trace_keeps_the_key_readable_and_drops_an_old_unkeyed_digest() -> None:
    old = {"key": "pytest -k <str:f625cc34> /Users/jdoe/a.py", "key_version": 1}
    assert (
        shared_command_run(old, "full_trace", b"k")["key"] == "pytest -k <str> /Users/<user>/a.py"
    )
    new = {"key": "pytest -k <str:12698a05>", "key_version": 2}
    assert shared_command_run(new, "full_trace", b"k") == new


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


def test_scripts_and_directories_key_apart() -> None:
    """MIT-1040: a heredoc an interpreter runs is its script; a manager's directory a target."""
    one, other = "python3 - <<'EOF'\nimport a\nEOF", "python3 - <<'EOF'\nprint(2)\nEOF"
    assert command_key(one) != command_key(other)
    assert command_key(one) == command_key(one.replace("python3", "python"))
    assert command_key("cat <<'EOF' | node\nthrow 1\nEOF").startswith("node <str:")
    assert command_key("cat > a.py <<'EOF'\nx = 1\nEOF\npytest") == "pytest"  # writes a file
    assert command_key("pnpm -C ui build") != command_key("pnpm -C api build")
    assert command_key("pnpm -C ui build") == command_key("pnpm --dir ui build")


@pytest.mark.parametrize(
    ("command", "key"),
    [
        # MIT-1040: a compound call is keyed by its check, past shell keywords and launchers.
        ("for t in a b; do cargo test -p core --test $t; done", "cargo test -p core --test $t"),
        ("if true; then npm run build; fi", "npm run build"),
        (
            "cd app && sed -i 's/a/b/' x.rs && cargo test -p core | tail; git status",
            "cargo test -p core",
        ),
        ("make check && git log --oneline -3", "make check"),  # an inspection is no check
        ("pnpm -C ui exec vitest run src/a.test.ts", "vitest run src/a.test.ts -C ui"),
        ("pnpm --dir api exec vitest run src/a.test.ts", "vitest run src/a.test.ts -C api"),
        ("pnpm exec vitest run src/a.test.ts", "vitest run src/a.test.ts"),
        ("uv run scripts/check.py", "python scripts/check.py"),
        ("python3 scripts/check.py", "python scripts/check.py"),
        ("pytest /tmp/xyz/test_a.py", "pytest <tmp>/test_a.py"),
        ("python3 - <<'EOF'\nprint('it''s')\nEOF\npytest", "pytest"),  # heredoc body is no command
    ],
)
def test_a_compound_call_is_keyed_by_its_check(command: str, key: str) -> None:
    assert command_key(command) == key
    assert KEY_VERSION == 3


@pytest.mark.parametrize(
    ("command", "key"),
    [
        ("pnpm -C ui", "pnpm -C ui"),  # nothing after the directory: once looped forever
        ("pnpm -C", "pnpm -C"),
        ("pnpm -C a -C b build", "pnpm build -C a -C b"),
    ],
)
def test_a_directory_option_with_nothing_after_it_ends(command: str, key: str) -> None:
    assert command_key(command) == key


JEST_PASS, JEST_FAIL = "Tests:       3 passed, 3 total", "Tests:       1 failed, 5 passed, 6 total"
VITEST_PASS, VITEST_FAIL = "      Tests  3 passed (3)", "      Tests  1 failed | 5 passed (6)"


def _has_error(text: str) -> bool:
    return "error" in text.lower()


@pytest.mark.parametrize(
    ("command", "exit_code", "output", "code"),
    [
        # Behind a masking pipe: an error or a shell failure line is a failure, else unknown.
        ("npm run build 2>&1 | tail -5", 0, "src/a.ts(3,1): error TS2304: x", 1),
        ("npm run build 2>&1 | tail -5", 0, "built in 2s", None),  # the 0 is tail's
        ("npm run build 2>&1 | tail -5", 1, "built in 2s", None),  # tail's or grep's 1
        ("npm run build 2>&1 | head -3", 0, "> app@1.0 build\n> tsc -p .", None),
        ("npm run build 2>&1 | tail -1", 0, "npm ERR! code ELIFECYCLE", 1),
        ("npm run build 2>&1 | tail -2", 0, "npm error code 2", 1),
        ("yarn build | tail -2", 0, "error Command failed with exit code 2.", 1),
        ("npx tsc --noEmit | tail -1", 0, "Found 3 errors in 2 files.", 1),
        ("pnpm build | tail -3", 0, "zsh: command not found: vite", 1),
        ("bash -c 'make | tail -3'", 0, "", None),
        ("pytest -q 2>&1 | tail -5", 0, "", None),  # a test run's pass needs its summary
        ("pytest -q 2>&1 | tail -5", 0, "1 failed in 0.1s", 1),
        ("cargo nextest run | tail -3", 0, "  Summary [ 0.1s] 10 tests run: 10 passed", 0),
        (
            "cargo nextest run | tail -3",
            0,
            "  Summary [ 0.1s] 10 tests run: 9 passed, 1 failed",
            100,
        ),
        # pipefail gives the pipe the check's code; `-k pipefail` does not.
        ("set -euo pipefail; npm run build | tail -3", 1, "done", 1),
        ("pytest -k pipefail | tail -3", 0, "", None),
        # A fallback after the check: its 0 is the fallback's.
        ("npm run build || echo 'build failed'", 0, "build failed", None),
        ("make || echo", 0, "", None),
        ("pytest || echo FAILED", 0, "1 failed in 0.1s", 1),
        # A call that can't fail is no check, nor is a negated one.
        ("npm run lint || true", 0, "", None),
        ("pytest; exit 0", 0, "1 failed in 0.1s", None),
        ("make || /bin/true", 0, "", None),
        ("make; true", 0, "", None),
        ("make 2>/dev/null || true | tail", 0, "", None),
        ("! grep -q foo a.py", 0, "", None),
        # Started in the background: only a runner summary tells.
        ("npm run dev > /tmp/dev.log 2>&1 &", 0, "", None),
        ("pytest & wait", 0, "1 failed in 0.1s", 1),
        # A step before the check: its failure is not the check's.
        ("sed -i 's/a/b/' a.py && pytest -q", 1, "sed: 1: bad", None),
        ("sed -i 's/a/b/' a.py && pytest -q", 1, "1 failed in 0.1s", 1),
        ("pip install foo && pytest", 1, "ERROR: no matching distribution", None),
        ("cd /nope && pytest", 1, "cd: no such file or directory: /nope", None),
        ("cd /nope && pytest", 1, "(eval):cd:1: no such file or directory: /nope", None),  # zsh
        ("cd /nope && make", 2, "bash: line 0: cd: /nope: No such file or directory", None),
        ("sleep 5 && curl -sf localhost:3000", 22, "", 22),
        ("true && make", 2, "", 2),
        ("npm ci && npm run lint", 1, "  3:1  error  'x' is not defined\n\n✖ 1 problem", 1),
        ("cd app && pytest -q", 1, "", 1),  # `cd` says when it fails
        ("set -o pipefail; make | tail", 2, "", 2),  # nor does `set`
        # Several runs: the last summary is the main run's, if each run printed one.
        ("pytest a.py; pytest b.py", 0, "1 failed in 0.1s\n3 passed in 0.2s", 0),
        ("pytest a.py | tail -1; pytest b.py | tail -1", 0, "3 passed in 0.1s", None),
        (
            "pytest a.py | tail -1; pytest b.py | tail -1",
            0,
            "1 failed in 0.1s\n2 passed in 0.1s",
            0,
        ),
        ("pytest a.py | tail -1; pytest b.py | tail -1", 0, "3 passed in 0.1s\nE ImportError", 1),
        # One summary per line, its failure winning: jest's "1 failed, 5 passed" is one failure.
        ("npx jest a | tail -3; npx jest b | tail -3", 0, f"{JEST_PASS}\n{JEST_FAIL}", 1),
        ("npx jest a | tail -3; npx jest b | tail -3", 0, f"{JEST_FAIL}\n{JEST_PASS}", 0),
        ("npx vitest run a | tail; npx vitest run b | tail", 0, f"{VITEST_PASS}\n{VITEST_FAIL}", 1),
        # In a loop any failure is the check's.
        ("for t in a b; do pytest $t; done", 0, "1 failed in 0.1s\n3 passed in 0.1s", 1),
        ("for t in a b; do pytest $t; done", 0, "3 passed in 0.1s\nE   AssertionError", 1),
        ("pytest", None, "", None),
    ],
)
def test_the_exit_code_is_the_checks(
    command: str, exit_code: int | None, output: str, code: int | None
) -> None:
    """MIT-1040: a compound Bash call is judged by its check part, unknown where it can't be."""
    assert check_exit_code(command, exit_code, output, has_error=_has_error) == code
