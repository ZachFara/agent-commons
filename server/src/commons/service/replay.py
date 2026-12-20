"""Attribution model D on this machine: replay an injection with and without its entry.

Decision 2026-12-20-MIT-961-replay. For a retrieval: find the session's transcript and the
line that showed the entry, and the failing command it answered. Clone the repo into a scratch
directory at HEAD as it was then, re-apply the session's earlier edits from the transcript, and
check that the command still fails there. Then, each in a fresh clone, resume a copy of the
transcript cut just after the entry (arm A) and just before it (arm B), moved to the clone so
the arm never touches the user's files, and run the same command after each.

The arms run with COMMONS_FORK=1 (every hook does nothing, as in a capture fork), no MCP
server, none of the user's settings, and only file tools plus the check in Claude Code's
sandbox (`arm_settings`), with no network and no reads or writes outside the clone, so neither
arm gets another entry or reaches past the clone. Only a local store replays: the transcript
and the repo are on this machine.

The grading run is in an OS sandbox of its own (`sandbox`, MIT-1008): no network, writes only
to the clone, reads only it and the toolchain, and none of the user's environment
(`_check_environment`). An arm that changed tests, build or config files the session didn't
edit itself isn't graded (MIT-1002). What an arm changed is found by comparing digests of the
clone's files from before and after it, with no git run in the clone (MIT-1009).
"""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from commons.domain.commands import command_key
from commons.domain.errors import InvalidInputError, NotFoundError
from commons.domain.observations import MAX_TOKENS, is_test_command
from commons.domain.outcomes import OutcomeKind, VerdictResult
from commons.domain.replay import (
    FileEdit,
    Line,
    Reason,
    ReplayConfig,
    apply_edit,
    arm_copy,
    check_command,
    choose,
    edits_before,
    injection_index,
    move_root,
    tampered,
    verdict,
    without_index,
)
from commons.domain.survival import SHA
from commons.privacy.redaction import scrub
from commons.service import agent_text, sandbox
from commons.service.capture import (
    FORK_ENV,
    FORK_TIMEOUT,
    USAGE_KEYS,
    Connect,
    Execute,
    ForkResult,
    parse_output,
)
from commons.service.identity import configured_test_runners
from commons.service.survival import GIT_TIMEOUT, common_dir, run_git
from commons.store.counterfactuals import CounterfactualRun
from commons.store.replays import (
    ReplayTarget,
    candidates,
    finish_replay,
    replay_target,
    spent_today,
    start_replay,
)

CHECK_TIMEOUT = 600  # seconds for one run of the check
CLOCK_SKEW = timedelta(seconds=5)  # between the store's clock and the transcript's
_SESSION_ID = re.compile(r"[A-Za-z0-9-]{1,100}")
Check = Callable[[str, Path, Path], bool]  # (command, clone, directory) -> passed


class UnreplayableError(Exception):
    """Why a retrieval can't be replayed; its message goes in the verdict's evidence."""


@dataclass(frozen=True)
class Arm:
    """One side of a replay: whether the check passed after it, and what the fork spent."""

    passed: bool | None  # None: not graded, since the arm changed what grades it
    fork: ForkResult
    changed: tuple[str, ...] = ()  # grading files the arm changed beyond the session's edits

    def tokens(self) -> int:
        """Every token the fork read or wrote, cache included."""
        return sum(_count(self.fork.cost.get(key)) for key in USAGE_KEYS)

    def evidence(self) -> dict[str, object]:
        """Return what the verdict keeps about this arm."""
        changed = {"changed": list(self.changed)} if self.changed else {}
        return {"passed": self.passed, "error": self.fork.error, **self.fork.cost} | changed

    def problem(self) -> str | None:
        """Why the arm gives no verdict: it changed what grades it, or it errored.

        Hitting its turn limit is a bound, not an error.
        """
        if self.changed:
            return "the arm changed test, build or config files: " + ", ".join(self.changed[:5])
        error = self.fork.error
        return None if error is None or error.startswith("error_max_turns") else error


@dataclass(frozen=True)
class Replayed:
    """A finished replay: its verdict and what it spent."""

    retrieval_id: UUID
    result: VerdictResult
    tokens: int
    error: str | None


def sample(
    connect: Connect,
    config: ReplayConfig,
    *,
    execute: Execute | None = None,
    check: Check | None = None,
) -> list[Replayed]:
    """Replay the retrievals that matter most, within the day's count and token budget."""
    now = datetime.now(UTC)
    with connect() as conn:
        started, tokens = spent_today(conn, now)
        chosen = choose(candidates(conn, now), config.max_per_day - started)
    done = []
    for retrieval_id, reasons in chosen:
        if tokens >= config.budget_tokens_per_day:
            break
        found = run(connect, retrieval_id, config, reasons=reasons, execute=execute, check=check)
        tokens += found.tokens
        done.append(found)
    return done


def run(
    connect: Connect,
    retrieval_id: UUID,
    config: ReplayConfig,
    *,
    reasons: tuple[Reason, ...] = (),
    execute: Execute | None = None,
    check: Check | None = None,
) -> Replayed:
    """Replay one retrieval and record its verdict; the database isn't held while arms run."""
    with connect() as conn:
        target = replay_target(conn, retrieval_id)
        if target is None:
            msg = f"No counted retrieval {retrieval_id}."
            raise NotFoundError(msg)
        if not start_replay(conn, retrieval_id, reasons):
            msg = f"Retrieval {retrieval_id} was already replayed."
            raise InvalidInputError(msg)
    pair: Pair | None = None
    error: str | None = None
    try:
        pair = replay(target, config, execute or execute_arm, check or _run_check)
        error = next(filter(None, (arm.problem() for arm in pair.arms())), None)
    except UnreplayableError as unreplayable:
        error = str(unreplayable)
    result = (
        verdict(
            with_passed=pair.with_entry.passed is True, without_passed=pair.without.passed is True
        )
        if pair and not error
        else None
    )
    tokens = sum(arm.tokens() for arm in pair.arms()) if pair else 0
    evidence = (pair.evidence() if pair else {}) | {
        "status": "failed" if error else "done",
        "error": error,
        "tokens": tokens,
    }
    with connect() as conn:
        finish_replay(
            conn,
            retrieval_id,
            result or "unknown",
            check_passed=None if pair is None else pair.with_entry.passed,
            evidence=evidence,
            pair=None if result is None or pair is None else pair.runs(target),
        )
    return Replayed(retrieval_id, result or "unknown", tokens, error)


@dataclass(frozen=True)
class Pair:
    """Both arms of a replay, and the check that graded them."""

    with_entry: Arm
    without: Arm
    check_key: str
    base: str  # the commit the scratch copies started from
    test: bool  # whether the check runs tests

    def arms(self) -> tuple[Arm, Arm]:
        """Both arms, the one with the entry first."""
        return self.with_entry, self.without

    def evidence(self) -> dict[str, object]:
        """Return what the verdict keeps: the check, the commit and each arm."""
        return {
            "check": self.check_key,
            "base": self.base,
            "with": self.with_entry.evidence(),
            "without": self.without.evidence(),
        }

    def runs(self, target: ReplayTarget) -> tuple[CounterfactualRun, CounterfactualRun]:
        """Return the pair's two `counterfactual_runs` rows."""
        good: OutcomeKind = "tests_passed" if self.test else "error_resolved"
        bad: OutcomeKind = "tests_failed" if self.test else "error_persisted"
        rows = []
        for with_entry, arm in ((True, self.with_entry), (False, self.without)):
            cost = arm.fork.cost
            tokens_in = arm.tokens() - _count(cost.get("output_tokens"))
            rows.append(
                CounterfactualRun(
                    target.task_id,
                    target.entry_id,
                    with_entry=with_entry,
                    outcome=good if arm.passed else bad,
                    tokens_in=min(tokens_in, MAX_TOKENS),
                    tokens_out=min(_count(cost.get("output_tokens")), MAX_TOKENS),
                    wall_clock_seconds=_count(cost.get("duration_ms")) / 1000,
                )
            )
        return rows[0], rows[1]


@dataclass(frozen=True)
class _Plan:
    """Where and how to replay: the transcript's cut points, the repo and the check."""

    lines: list[Line]
    shown: int  # arm A's last line: the entry
    before: int  # arm B's last line
    repo: Path  # as the transcript spells it
    relative: Path  # the session's directory inside the repo
    command: str
    base: str
    test: bool


def replay(target: ReplayTarget, config: ReplayConfig, execute: Execute, check: Check) -> Pair:
    """Run both arms, each in its own scratch copy; UnreplayableError if it can't be faithful."""
    plan = _plan(target)
    edits = edits_before(plan.lines, plan.shown)
    recorded = _recorded(plan)
    arms = []
    for last in (plan.shown, plan.before):
        with scratch(plan.repo, plan.base) as root:
            checkout = _manifest(root)
            here = root / plan.relative
            roots = (str(plan.repo), str(root))
            apply_edits(edits, plan.repo, root)
            command = move_root(plan.command, roots)
            if last == plan.shown and check(command, root, here):
                msg = "the check passes in the scratch copy before the replay"
                raise UnreplayableError(msg)
            session = str(uuid4())
            _write_session(here, session, arm_copy(plan.lines, last, session, roots))
            fork = _fork(execute, arm_environment(session, config, target.model, command), here)
            changed = tampered(_changed(root, checkout), recorded)
            arms.append(Arm(None if changed else check(command, root, here), fork, changed))
    return Pair(arms[0], arms[1], target.check_key or "", plan.base, plan.test)


def _plan(target: ReplayTarget) -> _Plan:
    lines = _transcript_lines(target.session_id)
    shown = injection_index(lines, target.entry_id, target.retrieved_at - CLOCK_SKEW)
    before = None if shown is None else without_index(lines, shown)
    cwd = None if shown is None else lines[shown].get("cwd")
    if shown is None or before is None or not isinstance(cwd, str):
        msg = "the transcript doesn't show the entry after a line arm B can end at"
        raise UnreplayableError(msg)
    repo, relative = _repo(Path(cwd))
    runners = configured_test_runners()

    def key_of(command: str) -> str:
        return scrub(command_key(command, cwd, runners))

    key = target.check_key
    command = None if key is None else check_command(lines, shown, key, key_of)
    if command is None:
        msg = "no failing check before the entry, or its command isn't in the transcript"
        raise UnreplayableError(msg)
    base = _head_at(Path(cwd), _stamp(lines[shown]))
    test = is_test_command(command, runners)
    return _Plan(lines, shown, before, repo, relative, command, base, test)


def _recorded(plan: _Plan) -> set[str]:
    """Return the repo-relative paths every edit in the session's transcript touched."""
    paths = set()
    for edit in edits_before(plan.lines, len(plan.lines)):
        with suppress(ValueError):
            paths.add(Path(edit.path).relative_to(plan.repo).as_posix())
    return paths


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


# ---------------------------------------------------------------- transcripts


def claude_dir() -> Path:
    """Claude Code's own directory, where it keeps session transcripts."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def project_dir(directory: Path) -> Path:
    """Where Claude Code keeps the sessions started in `directory`.

    shortcut: Claude Code shortens names over 200 characters with a hash; scratch paths stay
    far shorter, and a session found by id is resumed wherever it is kept.
    """
    return claude_dir() / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(directory))


def _transcript_lines(session_id: str) -> list[Line]:
    found = (
        sorted((claude_dir() / "projects").glob(f"*/{session_id}.jsonl"))
        if _SESSION_ID.fullmatch(session_id)
        else []
    )
    if not found:
        msg = "the session's transcript is not on this machine"
        raise UnreplayableError(msg)
    lines = []
    for text in found[0].read_text(encoding="utf-8").splitlines():
        try:
            line = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(line, dict):
            lines.append(line)
    return lines


def _write_session(here: Path, session_id: str, text: str) -> None:
    folder = project_dir(here)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session_id}.jsonl").write_text(text, encoding="utf-8")


def _stamp(line: Line) -> datetime:
    stamp = line.get("timestamp")
    return datetime.fromisoformat(stamp) if isinstance(stamp, str) else datetime.now(UTC)


# ---------------------------------------------------------------- the scratch copy


def _repo(cwd: Path) -> tuple[Path, Path]:
    """Return the session's repo root, as the transcript spells it, and cwd's place in it."""
    prefix = run_git(
        cwd,
        lambda env: subprocess.run(
            ["/usr/bin/env", "git", "rev-parse", "--show-prefix"],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_TIMEOUT,
        ),
    )
    if prefix is None:
        msg = "the session's directory is not in a git repo on this machine"
        raise UnreplayableError(msg)
    relative = Path(prefix.strip())
    depth = len(relative.parts)
    return (cwd.parents[depth - 1] if depth else cwd), relative


def _head_at(cwd: Path, at: datetime) -> str:
    """Return the commit HEAD pointed at, at `at`, from the reflog of the session's worktree."""
    when = at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S +0000")
    out = run_git(
        cwd,
        lambda env: subprocess.run(
            ["/usr/bin/env", "sh", "-c", 'exec git rev-parse --verify --quiet "HEAD@{$AT}"'],
            cwd=cwd,
            env=env | {"AT": when},
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_TIMEOUT,
        ),
    )
    base = (out or "").strip()
    if not SHA.fullmatch(base):
        msg = "git can't say which commit HEAD was at then"
        raise UnreplayableError(msg)
    return base


@contextmanager
def scratch(repo: Path, base: str) -> Iterator[Path]:
    """Yield a throwaway clone of `repo` at commit `base`; remove it and its Claude sessions.

    The clone shares the repo's objects (`--shared`) and writes nothing in the repo itself.
    """
    root = Path(tempfile.mkdtemp(prefix="commons-replay-")).resolve()
    try:
        source = common_dir(repo)
        if source is None or not SHA.fullmatch(base) or _clone(source, root, base) is None:
            msg = "couldn't clone the repo at the session's commit"
            raise UnreplayableError(msg)
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)
        kept = project_dir(root)
        for folder in [kept, *kept.parent.glob(f"{kept.name}-*")]:
            shutil.rmtree(folder, ignore_errors=True)


def _clone(source: Path, root: Path, base: str) -> str | None:
    return run_git(
        root,
        lambda env: subprocess.run(
            [
                "/usr/bin/env",
                "sh",
                "-c",
                (
                    # run_git bans every transport; this clone needs only the local one, from
                    # a source common_dir already refused if it was a partial clone
                    "git -c protocol.file.allow=always "
                    'clone --quiet --shared --no-checkout -- "$SOURCE" . '
                    '&& git checkout --quiet --detach "$BASE" '
                    # no remote: a resumed session's push must not reach the user's repo
                    "&& git remote remove origin"
                ),
            ],
            cwd=root,
            env=env | {"SOURCE": str(source), "BASE": base},
            capture_output=True,
            text=True,
            check=False,
            timeout=GIT_TIMEOUT * 4,
        ),
    )


def apply_edits(edits: list[FileEdit], repo: Path, root: Path) -> int:
    """Re-apply the session's edits to files inside the repo; return how many applied.

    An edit that is already in the commit (or whose text is gone) doesn't apply and is skipped.
    """
    applied = 0
    for edit in edits:
        try:
            relative = Path(edit.path).relative_to(repo)
        except ValueError:
            continue  # outside the repo
        target = root / relative
        if ".." in relative.parts or not target.resolve().is_relative_to(root):
            continue
        text = target.read_text(encoding="utf-8") if target.is_file() else None
        changed = apply_edit(text, edit)
        if changed is not None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(changed, encoding="utf-8")
            applied += 1
    return applied


def _changed(root: Path, checkout: dict[str, str]) -> list[str]:
    """Return the clone's changed, added and deleted files since `checkout`, repo-relative.

    No git runs in the clone once the arm has had it: `.gitattributes` and a filter in
    `.git/config`, both the arm's to write, would make git run a program here (MIT-1009). A
    changed `.git/config` or `.git/info` file is listed, which is a grading file.
    shortcut: new files git would ignore aren't listed (a `.gitignore` that hides one is itself
    a change); list them too if an arm is seen grading through an ignored file.
    """
    now = _manifest(root)
    changed = {path for path in checkout.keys() | now.keys() if checkout.get(path) != now.get(path)}
    new = sorted(path for path in changed - checkout.keys() if not path.startswith(".git/"))
    return sorted(changed - _ignored(root, now, new))


def _manifest(root: Path) -> dict[str, str]:
    """Return a digest of every file in the clone, repo-relative.

    `.git` is left out but for its config and `info` files.
    """
    found = {}
    for top, folders, files in os.walk(root):  # never into a linked folder: it's one entry
        here = Path(top)
        if here == root and ".git" in folders:
            folders.remove(".git")
        for name in [*folders, *files]:
            path = here / name
            if path.is_symlink() or not path.is_dir():
                found[path.relative_to(root).as_posix()] = _digest(path)
    git = root / ".git"
    info = sorted((git / "info").iterdir()) if (git / "info").is_dir() else []
    for path in [git / "config", *info]:
        found[path.relative_to(root).as_posix()] = _digest(path)
    return found


def _digest(path: Path) -> str:
    """Return a file's sha256 and executable bit, a link's target, or another entry's kind."""
    try:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            return "link " + str(path.readlink())
        if not stat.S_ISREG(mode):
            return f"mode {stat.S_IFMT(mode):o}"
        with path.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
    except OSError:
        return "missing"
    return ("x " if mode & stat.S_IXUSR else "") + digest


def _ignored(root: Path, manifest: dict[str, str], paths: list[str]) -> set[str]:
    """Return which of `paths` git would ignore.

    Git answers in a new repo holding only copies of the clone's `.gitignore` files, so it
    reads none of the config or attributes the arm could have written.
    """
    if not paths:
        return set()
    with tempfile.TemporaryDirectory(prefix="commons-replay-ignore-") as mirror:
        for relative in manifest:
            source = root / relative
            if source.name == ".gitignore" and source.is_file() and not source.is_symlink():
                copy = Path(mirror, relative)
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, copy)
        out = run_git(
            mirror,
            lambda env: subprocess.run(
                [
                    "/usr/bin/env",
                    "sh",
                    "-c",
                    (
                        # check-ignore exits 1 when it ignores none of them
                        "git init --quiet || exit 2; "
                        'git check-ignore --no-index -z --stdin; [ "$?" -le 1 ]'
                    ),
                ],
                cwd=mirror,
                env=env,
                input="\0".join(paths),
                capture_output=True,
                text=True,
                check=False,
                timeout=GIT_TIMEOUT,
            ),
        )
    if out is None:
        msg = "git can't say which files the arm changed"
        raise UnreplayableError(msg)
    return {path for path in out.split("\0") if path}


def _check_environment(command: str, home: Path) -> dict[str, str]:
    """Return the grading run's whole environment: the user's PATH and LANG, a scratch HOME.

    The check runs code an unattended arm may have written, so nothing else is inherited: no
    API keys, tokens or credentials. Its temporary files go in the scratch HOME too.
    """
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        FORK_ENV: "1",
        "COMMONS_REPLAY_CHECK": command,
    }


def _run_check(command: str, root: Path, here: Path) -> bool:
    """Run the session's check command in the scratch copy, sandboxed; True if it exits 0."""
    with tempfile.TemporaryDirectory(prefix="commons-replay-home-") as home:
        fence = sandbox.environment([root, Path(home)])
        if fence is None:
            msg = "no OS sandbox to grade in: replay needs sandbox-exec (macOS) or bwrap (Linux)"
            raise UnreplayableError(msg)
        try:
            done = subprocess.run(
                [
                    "/usr/bin/env",
                    "sh",
                    "-c",
                    (
                        # The sandbox's arguments, one per line, then the check, which
                        # doesn't see them.
                        'set --; while IFS= read -r arg; do set -- "$@" "$arg"; done <<EOF\n'
                        "$COMMONS_SANDBOX_ARGS\nEOF\n"
                        'exec "$COMMONS_SANDBOX" "$@" /usr/bin/env -u COMMONS_SANDBOX '
                        '-u COMMONS_SANDBOX_ARGS sh -c "$COMMONS_REPLAY_CHECK"'
                    ),
                ],
                cwd=here,
                env=_check_environment(command, Path(home)) | fence,
                capture_output=True,
                text=True,
                check=False,
                timeout=CHECK_TIMEOUT,
            )
        except (OSError, subprocess.SubprocessError):
            return False
    return done.returncode == 0


# ---------------------------------------------------------------- the arms


# Deny by default (decision 2026-12-20-MIT-961-replay): the arm resumes text that can't be
# trusted, unattended, so it gets only file tools and the session's own check, no MCP server
# (Commons, claude.ai connectors or the user's), none of the user's settings, and Bash only
# inside Claude Code's sandbox. Neither its file tools nor its commands read or write outside
# the clone, and its commands reach no host (MIT-1008). Claude Code won't run its sandbox
# inside another one, so the arm can't also be wrapped in `sandbox`.
ARM_TOOLS = "Read,Glob,Grep,Edit,Write,Bash"
ARM_MCP_CONFIG = '{"mcpServers": {}}'


def arm_settings(command: str) -> dict[str, object]:
    """Return the arm's only settings: everything the arm may do beyond reading and editing."""
    return {
        "permissions": {
            # The whole check and each `&&` part, since agents drop a leading `cd`. shortcut:
            # a part Claude Code can't read as one rule stays denied (the grading run doesn't
            # need it); split on more operators if arms often can't run their check.
            "allow": [f"Bash({part})" for part in dict.fromkeys([command, *_parts(command)])],
            "deny": ["mcp__commons", "WebFetch", "WebSearch", "Task", "Agent"],
            "disableBypassPermissionsMode": "disable",
            "blockReadsOutsideWorkingDirectories": True,
            "blockWritesOutsideWorkingDirectories": True,
        },
        "disableClaudeAiConnectors": True,
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": False,
            "network": {"allowedDomains": [], "strictAllowlist": True},
        },
    }


def _parts(command: str) -> list[str]:
    return [part.strip() for part in command.split("&&") if part.strip()]


def arm_environment(
    session_id: str, config: ReplayConfig, model: str | None, command: str
) -> dict[str, str]:
    """Return what `execute_arm`'s script reads; values travel in the environment, quoted."""
    return {
        FORK_ENV: "1",
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
        "COMMONS_REPLAY_SESSION": session_id,
        "COMMONS_REPLAY_PROMPT": agent_text.REPLAY_PROMPT,
        "COMMONS_REPLAY_SETTINGS": json.dumps(arm_settings(command)),
        "COMMONS_REPLAY_TOOLS": ARM_TOOLS,
        "COMMONS_REPLAY_MCP": ARM_MCP_CONFIG,
        "COMMONS_REPLAY_MODEL": config.model or model or "",
        "COMMONS_REPLAY_TURNS": str(config.max_turns),
    }


def _fork(execute: Execute, environment: dict[str, str], here: Path) -> ForkResult:
    try:
        return parse_output(execute(environment, str(here)))
    except (OSError, subprocess.SubprocessError) as error:
        return ForkResult(f"{type(error).__name__}: {error}"[:200], {})


def execute_arm(environment: dict[str, str], cwd: str) -> str:
    """Run one arm with Claude Code in the scratch copy; return its JSON output."""
    completed = subprocess.run(
        [
            "/usr/bin/env",
            "sh",
            "-c",
            # The copy is already a new session: resuming it changes nothing the user has.
            (
                'exec claude --resume="$COMMONS_REPLAY_SESSION" --output-format=json '
                '--permission-mode=acceptEdits --max-turns="$COMMONS_REPLAY_TURNS" '
                '--strict-mcp-config --mcp-config="$COMMONS_REPLAY_MCP" '
                '--setting-sources= --settings="$COMMONS_REPLAY_SETTINGS" '
                '--tools="$COMMONS_REPLAY_TOOLS" '
                '${COMMONS_REPLAY_MODEL:+"--model=$COMMONS_REPLAY_MODEL"} '
                '-p "$COMMONS_REPLAY_PROMPT"'
            ),
        ],
        cwd=cwd,
        env={**os.environ, **environment},
        capture_output=True,
        text=True,
        check=False,
        timeout=FORK_TIMEOUT,
    )
    return completed.stdout
