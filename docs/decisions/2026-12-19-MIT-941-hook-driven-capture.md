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

Results (MIT-947, 2026-12-20): step 3 is built (`service/capture.py`, off by default:
`capture.trigger = fork`). Stop claims new recoveries within a daily budget and starts a
detached `commons capture run <recovery id>`, which resumes the session with
`--fork-session` and the capture prompt (`agent_text.CAPTURE_PROMPT`, prompt kind `capture`,
recorded as `recoveries.capture_prompt_version_id`). The copy proposes under its own task id;
its entries get `trigger_type = fork` (migration 0054), its cost and the recovery's
difficulty, and the recovery becomes `captured`, `declined` or `failed`. Only a local store
forks; hosted recoveries stay `pending`. Measured so far:
- Cache: `--disallowedTools` changes the tool list and missed the parent's cache entirely
  (Haiku, 18,508 tokens created, none read), while the same denials as settings permission
  rules read all 18,508 from cache, so the fork denies edits and commands through
  `--settings`. In the one eval smoke fork (Sonnet, `docs/eval/README.md`), 28,635 input
  tokens came from cache and 28,974 were written, so about half; why is open.
- Tools (MIT-995): the denylist left web, subagent and every other MCP server's tools open to a
  prompt injection in the transcript, so the fork now runs deny by default (`capture.FORK_FLAGS`):
  no built-in tools, only the commons server, no settings files, `dontAsk` with `search`,
  `propose` and `report` allowed. That gives up the cache: forking a 21,210-token Haiku session
  wrote 22,512 tokens to the cache and read 29,654 over three calls.
- Cost: a fork's `total_cost_usd` and `modelUsage` include the parent session's, so only the
  run's `usage` is recorded in `capture_cost`.
- Behavior: in the smoke run the fork answered the checklist one line each and declined
  because the agent had already proposed the same fix, which is the intended answer.
- The written eval scenarios are solved at the first fix by current models, so no session
  had two failed attempts; the eval's capture condition counts one fixed failure as a
  recovery. The comparison with agent-driven `propose` on the multi-turn set is still to run.
