# Hook-driven capture: recovery detection and a forked session
Status: Proposed
Date: 2026-12-19
Source: Zach's note "Agent Commons Project" §1, §2 steps 1 to 3, §8, §10 and §17
(Contributions); companion notes "Curia and Commons Trigger Design" §3 ("Writing") and "Why
Agents Don't Use Shared Memory".

Context: Capture today depends on the agent deciding to call `propose`, steered by the server's
instructions (decisions 0015, 0023, 0034). Agents almost never contribute voluntarily: in
"Delivery, Not Storage" (arXiv 2607.20972) agents made no memory calls in 114 turns even with a
relevant, pre-seeded store, while harness-driven delivery fired every time. ReasoningBank found
that more than half of self-judged successes on one domain were failures, so the agent also
can't be trusted to say when it solved something. The signal that something non-obvious was
solved is observable instead: a check that failed and later passed after the code changed.

Decision:
1. Code decides when to capture. Hooks record every Bash run as a command event with a
   normalized command key (program, subcommand and target, without env vars, `cd`, pipes into
   tail or grep, output flags, absolute paths, ports, temp paths and timestamps), the exit
   code, an error signature (error type plus message with paths and literals stripped, hashed),
   per-test results parsed from runner output, and the Bash tool's description.
2. A recovery is the same check failing at least twice with the code changing between attempts,
   then passing, in one session and task (a new user prompt starts a new task; subagents are
   tracked separately). "Same check" is matched cheapest first: test ID, normalized command key,
   error signature, the agent's stated intent, then a small logistic-regression classifier on
   cheap pair features for the ambiguous rest, fitted on 100 to 200 hand-labelled pairs.
   Fail-then-pass with no code change is flaky and excluded. Consecutive commands are never
   assumed to be the same check.
3. At a recovery the session is forked (`COMMONS_FORK=1`, so the fork's hooks don't fork
   again). The copy answers a strict yes/no checklist on whether the fix belongs in Commons and,
   if so, writes the contribution: symptom, cause, fix, failed approaches, anchors (files,
   packages, commands and flags the fix points to). Models over-approve, so the checklist is a
   versioned text surface with labelled test cases.
4. Each contribution records how it was captured: trigger type, the capture config (failure
   threshold, time window, trigger, prompt and checklist versions, and a hash of these), the
   capture cost, and the difficulty measures (attempts, time to fix, command length). Configs
   are randomized across captures so outcomes can say which settings produce entries that help.
5. Captured contributions enter the existing pipeline unchanged: secret scanning and redaction,
   the risk scanner, duplicate check, then review (decisions 0027, 0028, 0029). Nothing reaches
   another agent without review.
6. `propose` stays as the agent-initiated path, with its server instructions, and is no longer
   the main source of entries.

Consequences: capture no longer depends on wording an agent may ignore, and every contribution
carries the evidence (failing and passing check, diff, attempts) that attribution needs later.
It costs a forked session per recovery, which the capture cost makes visible. It works only
where Commons' hooks run (Claude Code first; other clients need adapters). Open: whether a fork
reuses the parent's prompt cache in practice, whether a non-zero Bash exit fires
PostToolUseFailure, and the two-week capture-only count of recoveries ("Curia and Commons
Trigger Design" §5) that says whether a shared commons is viable or this stays personal memory.
Revisit the thresholds once that count exists. Built in milestone M1 (Recovery capture).
