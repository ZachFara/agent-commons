"""Labelled command pairs for the learned matcher (MIT-946): extract, save, fit.

Usage:
  uv run python -m tools.matcher_pairs extract [TRANSCRIPT ...] [--sample 200]
      Reads Claude Code transcripts (default: every ~/.claude/projects/**/*.jsonl) and writes
      candidate pairs, with their command text, to .scratch/matcher-pairs.jsonl for labelling.
  uv run python -m tools.matcher_pairs save LABELS
      Joins LABELS (.scratch JSONL of {"id", "same": true|false}) to the extracted pairs and
      writes tools/matcher/pairs.jsonl: features, label, weight and split, never command text.
  uv run python -m tools.matcher_pairs fit
      Fits the logistic regression on the saved pairs' training split, picks the threshold for
      at least 0.9 precision on the held-out split, and prints the constants for
      `commons.domain.matcher` with held-out precision and recall.

A candidate pair is what the recovery detector would ask the matcher about: a command that
failed and a later check in the same transcript (one agent; a subagent has its own file),
with no user prompt between, within the capture window, whose exact command keys differ,
while the earlier key's failure is still open (its key hasn't passed since) and the later key
has no open failure of its own. Pairs are drawn by stratum (`SHARES`), each carrying its
stratum's weight (pairs in it / pairs drawn), so fitting and precision see the real mix. The
split is by transcript, so one session never sits on both sides. Commons session spools hold
the same sessions as the transcripts without their output (no error signatures or test ids),
so they are not read.
"""

import argparse
import hashlib
import json
import math
import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from commons.domain.commands import command_key
from commons.domain.matcher import (
    FEATURES,
    GAP_MINUTES,
    Attempt,
    description_words,
    features,
    probability,
)
from commons.domain.observations import is_test_command
from commons.domain.retries import parse_command
from commons.domain.test_results import parse_test_results
from commons.privacy.error_signatures import error_signature
from tools.replay_injections import EDIT_TOOLS, HARNESS_TEXT

ROOT = Path(__file__).resolve().parent.parent
EXTRACTED = ROOT / ".scratch" / "matcher-pairs.jsonl"
SAVED = ROOT / "tools" / "matcher" / "pairs.jsonl"
RUBRIC = ROOT / "tools" / "matcher" / "rubric.md"
LABELER = "agent (claude-opus-5-5)"  # Zach, 2026-12-19: an agent labels under the rubric
HELD_OUT = 4  # one transcript in four is held out
MIN_PRECISION = 0.9
MIN_HELD_OUT_HITS = 5  # a threshold must keep at least this many held-out true matches
RIDGE = 1.0
_EXIT = re.compile(r"Exit code (\d+)")
_KEY = b"matcher-pairs"  # overlap is the same under any key


@dataclass(frozen=True)
class Run:
    """A Bash call in a transcript, with what the matcher reads of it."""

    attempt: Attempt
    command: str
    description: str
    failed: bool
    edits_before: int  # edits seen in the transcript before it


@dataclass
class _Session:
    path: Path
    runs: list[Run] = field(default_factory=list)
    calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    edits: int = 0
    segment: int = 0
    segments: list[int] = field(default_factory=list)  # each run's segment


def rubric_version() -> int:
    """Return the labelling rubric's version, from its `Version:` line."""
    found = re.search(r"^Version: (\d+)$", RUBRIC.read_text(encoding="utf-8"), re.MULTILINE)
    if found is None:
        msg = f"{RUBRIC} has no Version line"
        raise ValueError(msg)
    return int(found.group(1))


def session_runs(path: Path) -> list[list[Run]]:
    """Return a transcript's Bash runs with a known exit code, split at each typed prompt."""
    session = _Session(path)
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            _read(session, record)
    split: dict[int, list[Run]] = {}
    for run, segment in zip(session.runs, session.segments, strict=True):
        split.setdefault(segment, []).append(run)
    return list(split.values())


def _read(session: _Session, record: dict[str, Any]) -> None:
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    typed = record.get("type") == "user" and not record.get("isMeta")
    typed = typed and not record.get("isCompactSummary")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
    for block in blocks if isinstance(blocks, list) else []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if (
            kind == "text"
            and typed
            and not str(block.get("text", "")).lstrip().startswith(HARNESS_TEXT)
        ):
            session.segment += 1
        elif kind == "tool_use" and block.get("name") in EDIT_TOOLS:
            session.edits += 1
        elif kind == "tool_use" and block.get("name") == "Bash":
            session.calls[str(block.get("id"))] = {**block, "at": record.get("timestamp")}
        elif kind == "tool_result" and (call := session.calls.get(str(block.get("tool_use_id")))):
            run = _run(call, block, record.get("cwd"), session.edits)
            if run is not None:
                session.runs.append(run)
                session.segments.append(session.segment)


def _run(call: dict[str, Any], result: dict[str, Any], cwd: object, edits: int) -> Run | None:
    arguments = call.get("input") or {}
    command, at = arguments.get("command"), call.get("at")
    output = result.get("content")
    if isinstance(output, list):
        output = "\n".join(str(part.get("text", "")) for part in output if isinstance(part, dict))
    output = str(output or "")
    exited = _EXIT.match(output)
    # An error with no exit code was denied, interrupted or timed out: nothing ran to judge.
    if (
        not isinstance(command, str)
        or not isinstance(at, str)
        or (result.get("is_error") and not exited)
    ):
        return None
    failed = bool(result.get("is_error"))
    found = error_signature(output) if failed else None
    tests = parse_test_results(output)
    description = str(arguments.get("description") or "")
    attempt = Attempt(
        key=command_key(command, cwd if isinstance(cwd, str) else None),
        at=datetime.fromisoformat(at),
        description_words=frozenset(description_words(description, _KEY)),
        signature=found.hash if found is not None else None,
        tests=frozenset(tests.ids("failed", "error", "passed"))
        if tests is not None
        else frozenset(),
        is_test=is_test_command(command),
    )
    return Run(attempt, command, description, failed, edits)


def _is_check(key: str) -> bool:
    parsed = parse_command(key)
    return bool(parsed.programs) and not parsed.expected_to_fail


def candidate_pairs(segment: list[Run]) -> Iterator[tuple[Run, Run]]:
    """Yield each (earlier failed run, later run) pair the detector would give the matcher."""
    window = timedelta(minutes=GAP_MINUTES)
    failing: dict[str, tuple[datetime, Run]] = {}  # key: (first failure, last failed run)
    for run in segment:
        key = run.attempt.key
        if not _is_check(key):
            continue
        failing = {k: v for k, v in failing.items() if run.attempt.at - v[0] <= window}
        if key not in failing:
            yield from ((last, run) for _, last in failing.values())
        if run.failed:
            failing[key] = (failing.get(key, (run.attempt.at, run))[0], run)
        else:
            failing.pop(key, None)


def _pair_record(
    path: Path, earlier: Run, later: Run
) -> tuple[tuple[float, ...], dict[str, object]]:
    session = hashlib.sha256(str(path).encode()).hexdigest()[:12]
    values = features(
        earlier.attempt, later.attempt, code_changed=later.edits_before > earlier.edits_before
    )
    ident = f"{session}:{earlier.attempt.at.isoformat()}:{later.attempt.at.isoformat()}"
    return values, {
        "id": hashlib.sha256(ident.encode()).hexdigest()[:16],
        "session": session,
        "features": [round(value, 4) for value in values],
        "earlier": {"command": earlier.command, "description": earlier.description},
        "later": {
            "command": later.command,
            "description": later.description,
            "failed": later.failed,
        },
        "minutes": round((later.attempt.at - earlier.attempt.at).total_seconds() / 60, 1),
    }


# Shares of the sample by stratum: similar pairs hold nearly every true match, so they are
# drawn most; each pair's weight restores the real mix.
SHARES = {"similar": 0.6, "same program": 0.25, "other": 0.15}
SIMILAR = 0.5


def stratum(values: tuple[float, ...]) -> str:
    """Name a pair's stratum from its features (FEATURES order)."""
    named = dict(zip(FEATURES, values, strict=True))
    if not named["same_program"]:
        return "other"
    # descriptions overlap less than keys do
    overlap = max(named["key_overlap"], named["description_overlap"] + 0.2)
    similar = overlap >= SIMILAR or named["same_target"] or named["same_signature"]
    return "similar" if similar else "same program"


def extract(paths: list[Path], sample: int) -> list[dict[str, object]]:
    """Return a stratified sample of candidate pairs, each with its stratum's weight.

    The sample is the pairs whose ids sort first: the same pairs on every run.
    """
    strata: dict[str, list[dict[str, object]]] = {name: [] for name in SHARES}
    for path in paths:
        for segment in session_runs(path):
            for earlier, later in candidate_pairs(segment):
                values, record = _pair_record(path, earlier, later)
                strata[stratum(values)].append(record)
    drawn: list[dict[str, object]] = []
    for name, records in strata.items():
        chosen = sorted(records, key=lambda record: str(record["id"]))[
            : round(sample * SHARES[name])
        ]
        drawn += [{**r, "stratum": name, "weight": len(records) / len(chosen)} for r in chosen]
    return drawn


def save(extracted: list[dict[str, Any]], labels: dict[str, bool]) -> list[dict[str, object]]:
    """Return the labelled pairs without their command text, ready to commit."""
    version = rubric_version()
    return [
        {
            "id": record["id"],
            "features": record["features"],
            "same": labels[record["id"]],
            "weight": round(record["weight"], 3),
            "held_out": int(record["session"], 16) % HELD_OUT == 0,
            "rubric": version,
            "labeler": LABELER,
        }
        for record in extracted
        if record["id"] in labels
    ]


Labelled = tuple[tuple[float, ...], bool, float]  # features, same check, weight


def fit(rows: list[Labelled], steps: int = 30) -> tuple[float, ...]:
    """Fit a ridge-penalised logistic regression by Newton's method (IRLS).

    The fit ignores the weights: the strata are drawn so there are true matches to learn
    from, and the weights would shrink them to nothing. The threshold, chosen with weights,
    is what keeps the real mix's precision.
    """
    size = len(FEATURES) + 1
    beta = [0.0] * size
    for _ in range(steps):
        gradient = [-RIDGE * b if i else 0.0 for i, b in enumerate(beta)]
        hessian = [[RIDGE if i == j and i else 0.0 for j in range(size)] for i in range(size)]
        for values, same, _ in rows:
            x = (1.0, *values)
            p = probability(values, tuple(beta))
            for i in range(size):
                gradient[i] += (float(same) - p) * x[i]
                for j in range(size):
                    hessian[i][j] += p * (1 - p) * x[i] * x[j]
        beta = [b + step for b, step in zip(beta, _solve(hessian, gradient), strict=True)]
    return tuple(round(b, 4) for b in beta)


def _solve(matrix: list[list[float]], vector: list[float]) -> list[float]:
    """Solve matrix @ x = vector by Gaussian elimination with partial pivoting."""
    size = len(vector)
    rows = [[*row, value] for row, value in zip(matrix, vector, strict=True)]
    for col in range(size):
        pivot = max(range(col, size), key=lambda r: abs(rows[r][col]))
        rows[col], rows[pivot] = rows[pivot], rows[col]
        for r in range(size):
            if r != col:
                factor = rows[r][col] / rows[col][col]
                rows[r] = [a - factor * b for a, b in zip(rows[r], rows[col], strict=True)]
    return [rows[i][size] / rows[i][i] for i in range(size)]


@dataclass(frozen=True)
class Scores:
    """Held-out precision and recall at a threshold, weighted to the real mix of pairs."""

    threshold: float
    precision: float
    recall: float
    hits: int  # held-out true matches at or above the threshold, unweighted


def scores(rows: list[Labelled], coefficients: tuple[float, ...], threshold: float) -> Scores:
    """Return weighted precision and recall of matching at or above `threshold`."""
    hit = [
        (same, weight)
        for values, same, weight in rows
        if probability(values, coefficients) >= threshold
    ]
    true = sum(weight for same, weight in hit if same)
    found = sum(weight for _, weight in hit)
    positives = sum(weight for _, same, weight in rows if same)
    return Scores(
        threshold,
        true / found if found else 1.0,
        true / positives if positives else 0.0,
        sum(1 for same, _ in hit if same),
    )


def choose_threshold(rows: list[Labelled], coefficients: tuple[float, ...]) -> Scores | None:
    """Return the lowest threshold with MIN_PRECISION and MIN_HELD_OUT_HITS; None if none has."""
    # Rounded down, so a committed threshold keeps every pair the chosen one kept.
    candidates = sorted({_floor(probability(values, coefficients)) for values, _, _ in rows})
    for threshold in candidates:
        found = scores(rows, coefficients, threshold)
        if found.precision >= MIN_PRECISION and found.hits >= MIN_HELD_OUT_HITS:
            return found
    return None


def _floor(value: float) -> float:
    return math.floor(value * 10_000) / 10_000


def load(path: Path = SAVED) -> tuple[list[Labelled], list[Labelled]]:
    """Return the saved pairs as (training, held out)."""
    train: list[Labelled] = []
    held: list[Labelled] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        (held if row["held_out"] else train).append(
            (tuple(row["features"]), bool(row["same"]), float(row["weight"]))
        )
    return train, held


def _write(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in records), encoding="utf-8"
    )


def _report(train: list[Labelled], held: list[Labelled]) -> str:
    coefficients = fit(train)
    chosen = choose_threshold(held, coefficients)
    named = ", ".join(
        f"{n}={w}" for n, w in zip(("intercept", *FEATURES), coefficients, strict=True)
    )
    lines = [
        (
            f"pairs: {len(train)} training ({sum(s for _, s, _ in train)} same), "
            f"{len(held)} held out ({sum(s for _, s, _ in held)} same)"
        ),
        f"COEFFICIENTS = {coefficients}",
        f"  {named}",
    ]
    if chosen is None:
        lines.append(f"THRESHOLD = None  (no threshold reaches {MIN_PRECISION} precision)")
    else:
        lines.append(f"THRESHOLD = {chosen.threshold}")
    # Held-out precision and recall at each held-out true match's score, highest first.
    for values in sorted(
        (v for v, same, _ in held if same), key=lambda v: -probability(v, coefficients)
    ):
        found = scores(held, coefficients, _floor(probability(values, coefficients)))
        lines.append(
            f"  at {found.threshold}: precision {found.precision:.3f}, "
            f"recall {found.recall:.3f}, {found.hits} held-out true matches"
        )
    return "\n".join(lines)


def main() -> int:
    """Run the subcommand given on the command line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    extracting = commands.add_parser("extract")
    extracting.add_argument("files", nargs="*", type=Path)
    extracting.add_argument("--sample", type=int, default=200)
    saving = commands.add_parser("save")
    saving.add_argument("labels", type=Path)
    commands.add_parser("fit")
    args = parser.parse_args()
    if args.command == "extract":
        files = args.files or sorted((Path.home() / ".claude" / "projects").rglob("*.jsonl"))
        _write(EXTRACTED, extract(files, args.sample))
        print(f"wrote {EXTRACTED}")
    elif args.command == "save":
        extracted = [
            json.loads(line) for line in EXTRACTED.read_text(encoding="utf-8").splitlines()
        ]
        labels = {
            row["id"]: bool(row["same"])
            for row in map(json.loads, args.labels.read_text(encoding="utf-8").splitlines())
        }
        _write(SAVED, save(extracted, labels))
        print(f"wrote {SAVED}")
    else:
        print(_report(*load()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
