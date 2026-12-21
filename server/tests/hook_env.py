"""Run `commons hook` the way Claude Code does: JSON on stdin, JSON (maybe) on stdout."""

import io
import json
import uuid
from pathlib import Path
from typing import Any

import psycopg
import pytest

from commons.cli.main import main
from commons.service.identity import EVAL_HOLDOUT_OFF


class HookEnv:
    """A committed reporter identity plus a private state dir, for hook tests."""

    def __init__(self, database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.database_url = database_url
        self.state_dir = tmp_path / "state"
        self.config_path = tmp_path / "config.json"
        self.monkeypatch = monkeypatch
        monkeypatch.setenv("COMMONS_DATABASE_URL", database_url)
        monkeypatch.setenv("COMMONS_CONFIG", str(self.config_path))
        monkeypatch.setenv("COMMONS_STATE_DIR", str(self.state_dir))
        monkeypatch.setenv(EVAL_HOLDOUT_OFF, "1")  # init() turns the holdout off
        self.pseudonym = f"hooker-{uuid.uuid4().hex[:8]}"

    def init(self, privacy: str = "entry") -> None:
        assert main(["init", "--pseudonym", self.pseudonym, "--privacy", privacy]) == 0
        # Hook tests check everything but the holdout (test_holdout.py), so it never withholds.
        config = json.loads(self.config_path.read_text(encoding="utf-8"))
        config["injection"] = {"holdout_rate": 0}
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def run(self, event: str, payload: dict[str, Any] | str) -> dict[str, Any] | None:
        """Run the hook; return its parsed stdout, or None if it printed nothing."""
        text = payload if isinstance(payload, str) else json.dumps(payload)
        stdout = io.StringIO()
        self.monkeypatch.setattr("sys.stdin", io.StringIO(text))
        self.monkeypatch.setattr("sys.stdout", stdout)
        assert main(["hook", event]) == 0
        out = stdout.getvalue()
        return json.loads(out) if out else None

    def task_id(self, session_id: str) -> str:
        """Return the task SessionStart made for the session; the hooks don't show it (MIT-1022)."""
        with psycopg.connect(self.database_url) as conn:
            row = conn.execute("SELECT id FROM tasks WHERE session_id = %s", (session_id,))
            found = row.fetchone()
        assert found is not None
        return str(found[0])

    def log(self) -> str:
        path = self.state_dir / "hooks.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""
