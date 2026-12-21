"""What a Bash command changes besides its output: files and the environment (MIT-1033)."""

import pytest

from commons.domain.commands import command_setup, command_target, target_scopes
from commons.domain.observations import ran_tests
from commons.domain.shell_changes import UNKNOWN_FILE, env_changes, written_files

HEREDOC_EDIT = "python3 - <<'E'\np='app/money.py'\ns=open(p).read()\nopen(p,'w').write(s)\nE"


@pytest.mark.parametrize(
    ("command", "written"),
    [
        ("cat > app/ids.py <<'EOF'\nclass Ids: ...\nEOF", ["app/ids.py"]),
        ("echo 'x = 1' >> app/conf.py", ["app/conf.py"]),
        ("echo ok | tee -a notes.md", ["notes.md"]),
        ("sed -i '' 's/a/b/' app/x.py", [UNKNOWN_FILE]),
        ("sed -i.bak -e 's/a/b/' app/x.py", [UNKNOWN_FILE]),
        ("perl -pi -e 's/a/b/' app/x.py", [UNKNOWN_FILE]),
        ("cp app/old.py app/new.py", ["app/new.py"]),
        ("mv -f app/a.py app/b.py", ["app/b.py"]),
        ("patch -p1 < fix.diff", [UNKNOWN_FILE]),
        ("git apply fix.diff", [UNKNOWN_FILE]),
        ("git checkout -- app/x.py", [UNKNOWN_FILE]),
        ("git restore app/x.py", [UNKNOWN_FILE]),
        ("git checkout main -- app/x.py", [UNKNOWN_FILE]),
        (HEREDOC_EDIT, [UNKNOWN_FILE]),
        ("python -c \"from pathlib import Path; Path('a.py').write_text('x')\"", [UNKNOWN_FILE]),
        ("node -e \"require('fs').writeFileSync('a.js', 'x')\"", [UNKNOWN_FILE]),
        ("cd app && sed -i 's/a/b/' x.py && uv run pytest -q", [UNKNOWN_FILE]),
    ],
)
def test_each_bash_edit_form_writes_files(command: str, written: list[str]) -> None:
    assert written_files(command) == written


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q 2>&1 | tail -5",
        "pytest > /tmp/out.log 2>/dev/null",
        "cat app/x.py",
        "sed -n 1,20p app/x.py",
        "python3 - <<'E'\nprint(open('app/x.py').read())\nE",
        "git stash",
        "git stash list",
        "git checkout main",
        "git checkout -b fix/x",
        "git diff --cached",
        # A check's redirected output is its log, not code.
        "pytest tests/test_a.py > out.log",
        "npm run build > build.log 2>&1",
        "make test 2> err.txt",
        "echo hi 2> err.txt",
        "git diff > x.patch",
        # Nor is a check's output piped to a file.
        "pytest 2>&1 | tee run.log",
        "pytest tests/a.py 2>&1 | tee -a test.log",
        "npm run build 2>&1 | tail -20 > build.log",
        # A write call in a search pattern is a read.
        "grep -rn '.write_text(' src",
        "rg 'writeFileSync(' .",
        "grep -rn -e '.write_text(' src",
        "git log -S 'open(path, \"w\")'",
        "git apply --check fix.diff",
        "patch --dry-run -p1 < fix.diff",
        "cp app/x.py /tmp/x.py",
        "perl -Mstrict -e 'print 1'",
        "grep -rn open app",
    ],
)
def test_reads_and_temp_writes_change_no_file(command: str) -> None:
    assert written_files(command) == []


@pytest.mark.parametrize(
    "command",
    [
        "pip install -U requests",
        "python -m pip install eslint==9",
        "uv pip install pandas",
        "uv add httpx",
        "npm install -D eslint@9.15.0",
        "pnpm up react",
        "brew upgrade postgresql@17",
        "cargo add serde",
        "export BW_SESSION=abc",
        "unset NODE_OPTIONS",
        "BW_SESSION=abc",
        "git config user.email a@b.c",
        "gcloud config set project demo",
        "gcloud auth application-default login",
        "gcloud projects add-iam-policy-binding demo --role=roles/viewer",
        "npm config set registry https://r.example",
        "gh auth login --with-token",
        "bw unlock --raw",
        "docker compose up -d --wait",
        "docker restart db",
        "systemctl restart nginx",
        "chmod +x run.sh",
    ],
)
def test_environment_changes_are_found(command: str) -> None:
    assert env_changes(command) == [command]


@pytest.mark.parametrize(
    "command",
    [
        "pip list",
        "npm config get registry",
        "git config --get user.email",
        "git config user.email",
        "git config --global core.editor",
        "gcloud auth print-access-token",
        "brew services list",
        "docker ps",
        "env",
        "NODE_ENV=test npm test",
        "cd app",
    ],
)
def test_reads_change_no_environment(command: str) -> None:
    assert env_changes(command) == []


def test_an_install_before_a_check_is_the_change_not_the_check() -> None:
    assert env_changes("pip install -e . && pytest -q") == ["pip install -e ."]


def test_target_scopes_name_each_target_and_its_ancestors_under_the_runner() -> None:
    [scope] = target_scopes("pytest -p no:cacheprovider tests/test_a.py::test_x")
    assert scope == [
        f"pytest\0\0{t}" for t in ("", "tests", "tests/test_a.py", "tests/test_a.py::test_x")
    ]
    assert target_scopes("npm run test") == [["npm run test\0\0"]]
    # Worker counts and a package manager's directory run every test (MIT-1040).
    workers = "vitest run src --maxWorkers=2 --minWorkers=1 -C ui"
    assert target_scopes(workers) == target_scopes("vitest run src") != []
    # A selection narrows the run; its targets' unselected ancestors come first.
    [selected] = target_scopes("jest -t slow tests")
    assert selected == [
        "jest\0\0",
        "jest\0\0tests",
        "jest\0-t slow\0",
        "jest\0-t slow\0tests",
    ]


@pytest.mark.parametrize(
    "key",
    [
        "pytest --deselect tests/test_a.py::test_x tests",
        "pytest --ignore tests/test_a.py",
        "pytest --ignore=tests/test_a.py",
        "pytest -k <str:5f82e06a> tests",
        "pytest -m <str:5f82e06a>",
        "pytest --co",
        "pytest --collect-only tests",
        "pytest --version",
        "cargo test -- --skip parse_money",
        "jest --testPathIgnorePatterns src/a.test.js",
        "go test ./... -skip TestX",
        "go test -run TestX ./...",
        "vitest run --exclude src/a.test.ts",
        "mocha --exclude test/a.spec.js",
    ],
)
def test_a_run_that_may_exclude_tests_or_runs_none_covers_nothing(key: str) -> None:
    assert target_scopes(key) == []


@pytest.mark.parametrize(
    "key",
    [
        "pytest -x -s -rA --tb=short -p no:cacheprovider tests",
        "pytest -xvs -n0 -p no:cacheprovider tests/test_utils.py",
        "cargo test --release -- --nocapture",
        "go test -race -count=1 ./...",
        "jest --runInBand --ci src",
    ],
)
def test_options_that_keep_every_test_keep_coverage(key: str) -> None:
    assert target_scopes(key) != []


@pytest.mark.parametrize(
    ("output", "ran"),
    [
        ("5 passed in 0.12s", True),
        ("test result: ok. 9 passed; 0 failed", True),
        ("Tests:       9 passed, 9 total", True),
        ("Ran 3 tests in 0.001s\n\nOK", True),
        ("ok  \texample.com/app\t0.012s", True),
        ("pytest 8.3.0", False),
        ("usage: pytest [options]", False),
        ("test result: ok. 0 passed; 0 failed", False),
        ("ok  \texample.com/app\t[no test files]", False),
    ],
)
def test_a_quiet_pass_needs_a_summary_of_tests_run(output: str, *, ran: bool) -> None:
    assert ran_tests(output) is ran


def test_the_setup_is_what_the_key_leaves_out() -> None:
    assert command_setup("bw list items") == "bw"
    assert command_setup("BW_SESSION=x bw list items 2>&1 | tail") == "BW_SESSION=x bw"
    assert command_setup("/opt/pg17/bin/pg_restore -d app dump") == "/opt/pg17/bin/pg_restore"
    assert command_setup("cd web && timeout 60 npm run build") == "timeout 60 npm"
    assert command_setup("cd web && npm run build") == command_setup("npm run build")


def test_a_command_target_is_its_key_without_options() -> None:
    assert command_target("pg_restore --no-owner -d app dump") == "pg_restore app dump"
    assert command_target("curl -sL https://api.example/a") == "curl https://api.example/a"
    assert command_target("kubectl get svc") != command_target("kubectl get pods")
    assert command_target("grep -n x a.py") is None  # no check
