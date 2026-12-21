"""What a Bash command changes besides its output: files and the environment (MIT-1033)."""

import pytest

from commons.domain.commands import command_program, command_setup, target_scopes
from commons.domain.shell_changes import UNKNOWN_FILE, env_changes, written_files

HEREDOC_EDIT = "python3 - <<'E'\np='app/money.py'\ns=open(p).read()\nopen(p,'w').write(s)\nE"


@pytest.mark.parametrize(
    ("command", "written"),
    [
        ("cat > app/ids.py <<'EOF'\nclass Ids: ...\nEOF", ["app/ids.py"]),
        ("echo 'x = 1' >> app/conf.py", ["app/conf.py"]),
        ("pytest 2>&1 | tee run.log", ["run.log"]),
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
        ("git stash", [UNKNOWN_FILE]),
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
        "git stash list",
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
    # A selection narrows the run; its targets' unselected ancestors come first.
    [selected] = target_scopes("pytest -k slow tests")
    assert selected == [
        "pytest\0\0",
        "pytest\0\0tests",
        "pytest\0-k slow\0",
        "pytest\0-k slow\0tests",
    ]


def test_the_setup_is_what_the_key_leaves_out() -> None:
    assert command_setup("bw list items") == "bw"
    assert command_setup("BW_SESSION=x bw list items 2>&1 | tail") == "BW_SESSION=x bw"
    assert command_setup("/opt/pg17/bin/pg_restore -d app dump") == "/opt/pg17/bin/pg_restore"
    assert command_setup("cd web && timeout 60 npm run build") == "cd web timeout 60 npm"


def test_a_command_program_is_its_program_and_subcommand_never_an_interpreter() -> None:
    assert command_program("bw list items") == "bw list"
    assert command_program("pg_restore -d app dump") == "pg_restore"
    assert command_program("python scripts/a.py") is None
    assert command_program("grep -n x a.py") is None  # no check
