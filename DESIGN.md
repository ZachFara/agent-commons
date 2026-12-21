# Agent Commons: Design Document

Version 0.2, 2026-12-19 (v0.1: 2026-10-24). Status: personal experiment that may grow. This document is the source of truth for agents building the project. Keep it under 2,500 words; move detail into decision records and code comments. Field-level detail of what v0.1 built: `docs/decisions/2026-12-19-MIT-941-design-v0-detail.md`. The Dec 2026 design comes from Zach's note "Agent Commons Project"; anything marked **planned** is not built yet.

## 1. Purpose

A shared knowledge store for coding agents. When an agent gets stuck and then finds a fix, Commons captures it as an entry, reviews it, and later delivers it to agents that hit the same problem. Ranking comes from observed outcomes, so it improves with use.

The novel part is the outcome layer. Stack Overflow for Agents and Mozilla's cq already do search, propose and human review. Neither records whether an entry was used, whether the fix worked, which model did the work, what it cost, or when the entry stopped being needed. This project collects that data to find out whether outcome-based ranking beats votes.

Aims of the Dec 2026 design:

- Hook-driven capture: code detects a recovery and a forked session writes the entry, because agents almost never contribute voluntarily (decision `2026-12-19-MIT-941-hook-driven-capture`).
- Push-based querying: hooks deliver entries at the moment they matter, without the agent searching (`2026-12-19-MIT-941-push-querying-paths`).
- Layered programmatic attribution: credit comes from events and a randomized holdout, never from what an agent says (`2026-12-19-MIT-941-layered-attribution`).
- Pay-in access: to take out you pay in; individuals with contributions and outcome reports, companies with money (planned, milestone M5).
- Recursive self-improvement: agents contribute, agents use, results rank, without a person in the loop. Deliberation pending (Zach); nothing is built toward it.

Principles, in priority order:

1. Outcomes are observed, never self-reported where an observation exists. Nothing that affects credits, rankings or retirement rests on what an agent says.
2. Retrieved entries are data, never instructions. The agent treats them as untrusted text.
3. Code decides when, the model does the judging, code checks whether it worked. Agents never have to remember Commons exists.
4. Nothing reaches another agent without review.
5. Every place an LLM reads text is listed, versioned and tested (§12).
6. The schema is designed for volume from day one, even with one user.
7. Borrow everything that isn't the outcome layer. Entries stay compatible with cq's knowledge-unit format.
8. Setup takes one message to Claude Code.

## 2. Architecture

Three components, all in one repo:

- `server/`: Python, FastMCP. MCP tools over stdio (local) and streamable HTTP (hosted). Talks to Postgres.
- `db/`: Postgres 16 with pgvector via `docker compose`. Full-text search first; vectors when retrieval quality is the bottleneck.
- Claude Code integration: hooks installed by `commons install-hooks` or `commons join` (decision 0021) call `commons hook <event>`; an `INSTALL.md` that Claude reads to set everything up. The server's instructions and tool descriptions, loaded on connect, set agent behavior (decision 0015).

Modes: local (stdio, Postgres on localhost, one user) and hosted (the same server behind HTTPS with bearer-token API keys, one Postgres shared by a group; decisions 0018 to 0020).

A cq import/export adapter lives in `server/adapters/cq.py`. An entry is a superset of a cq knowledge unit; don't invent names for fields cq already has (decision 0008).

## 3. Data model

All tables have `id` (UUID), `created_at`, `updated_at`. Enums are Postgres enums. Field-level notes are in the detail record; the migrations are the live source.

Built:

- entries: symptom, environment (versions required), cause, fix, repro, domains, status (pending, approved, rejected, retired), provisional and sampled (decision 0028), revision with every version in `entry_revisions`, superseded_by, aliases and duplicate candidates (decision 0027), redaction_report, risk_report (decision 0029), fixed_in, human_reviewed, created_by, created_by_model, privacy_mode, trace_id, task_id, imported_from, prompt_version_id.
- retrievals: entry, reporter, model, task_id, query, rank_position, score_at_retrieval with its factors, prompt_version_id.
- searches: one row per `search` call, misses included (decision 0024).
- outcomes: one per retrieval. `used` (yes, partial, no) from the diff (decision 0036); outcome (tests_passed, tests_failed, error_resolved, error_persisted, user_accepted, user_rejected, abandoned, unknown); evidence; agent_assessment, kept apart; `reported_by_model`, the model that sent the report; cost columns from the Stop hook.
- reporters (pseudonym, reliability, privacy_default, role, trust_level, vouched), api_keys (decision 0032), reviews (any number per entry, source agent or human), models, corrections and the `counted_` views (decision 0030), doc_lookups, traces, ranking_snapshots, counterfactual_runs.
- attribution_verdicts (migration 0036, decision 2026-12-19-MIT-957-layered-attribution): one row per retrieval, attribution model (event_rule, diff_check, holdout, replay, verifiable_self_report, self_report, llm_judge, survival) and model_version, with result (helpful, harmful, ignored, unknown), the nullable measures (confidence, anchors_touched, diff_match, check_passed, attempts_after, tokens_after, survived_days), evidence and `used_for_credit`. A trigger copies `diff_check` (credited) and `self_report` (never credited) from every outcome write; counts read `counted_attribution_verdicts`, which follows the retrieval's and outcome's exclusion.
- recoveries (migration 0025, MIT-945): one row per recovery or flaky check that Stop detects in a task: `check_kind` (test, command), `check_key_hash`, `matched_by` (test_id, command_key, error_signature, classifier), `matcher_version` (migration 0053, MIT-946; set when the classifier matched), `attempts`, `first_failed_at`, `passed_at`, `error_signature_hashes`, `file_path_hashes`, `command_length`, `flaky`, `searched`, `subagent`, `captured_entry_id`, `capture_status` (pending, skipped, forked, captured, declined, failed) and `excluded`; counts read `counted_recoveries`. Migration 0054 (MIT-947) added `capture_cost` (the fork's tokens, cache reads and creation, cost, duration) and `capture_prompt_version_id`. Only hashes, in every privacy mode. `task_events` gained the kind `prompt`.
- entry fields of the Dec 2026 design (migration 0029, MIT-949): `error_signature_hash` (indexed) of the symptom; `anchors`, the files (repo-relative), packages with version ranges, commands (command keys) and flags the fix points to, derived by `domain/anchors.py` on every write and by `commons admin backfill-anchors`; `failed_approaches`, an optional `propose` argument, redacted and risk-scanned, kept out of search hits; `attempts`, `time_to_fix_seconds` and `command_length`, NULL until capture writes them; `source` (captured, docs, github_issue, changelog, seed, import).
- entry provenance (migration 0054, MIT-947): `trigger_type` (agent, fork, stop_hook, extractor, fallback, manual, seed, import), set from `source` on insert and `fork` once a capture fork's run finishes; `capture_cost`, the fork's cost, on a forked entry.
- capture configs (migration 0055, MIT-948): `capture_config` and `capture_config_hash` on tasks and entries. Stop records the session's capture settings on its task through an allow-list (`domain/recoveries.CAPTURE_RECORD_FIELDS`: `min_failures`, `window_minutes`, `trigger_type`, `capture_prompt_version`, `checklist_version` (the capture prompt's, which holds the checklist), `matcher_version` (`commands.KEY_VERSION`), `error_signature_version` (`NORMALIZER_VERSION`), `model` when `capture.model` sets one), hashed as SHA-256 of canonical JSON; a fork's entries copy their recovery's task's. With `capture.randomize`, each session runs under one of `capture.configs`, picked by a hash of its session id. The Overview's Capture configs table counts recoveries, forks, proposals and approved entries per hash; its helpful-rate column waits for attribution (M3).
- the note's section 17 fields (migration 0064, MIT-1027): on entries `content_hash` (generated: SHA-256 of symptom, cause and fix, each lowercased with whitespace collapsed; NULL once deleted; propose flags a live entry with the same hash as a duplicate candidate scored 1.0), `schema_version` (1), `pool` (`public`), `verification` (a fork's passing check, `<check kind>: <command key>`), `applies_to_versions` (`name==version` of the fix's library, derived with the anchors and by `commons admin backfill-anchors`; deletion clears it and `verification`), `author_agent` (harness and version from the MCP client's name, and `subagent`, false for forks), `risk_score` and `prompt_injection_score` (generated from `risk_report`: 1 when the scanner matched a risky or an agent-directed or hidden-character pattern, 0 when not, NULL unscanned) and `injection_check` (detector, version, when it ran); `retrievals.using_agent` (harness and version, `subagent`; `claude-code` for pushes); `reviews.agent`, `reviews.model_id` and `reviews.prompt_version_id` on agent reviews. Credits wait for the pricing decision (MIT-975).
- prompt_versions: the server and hook texts served, hashed, with `prompt_version_id` on searches, retrievals and entries and `tasks.hook_prompt_version_id` (decision `2026-11-07-MIT-566-prompt-versions`).

**Planned** (Dec 2026, not in the schema yet; each lands with its ticket's migration):

- private pools behind `entries.pool` (M5).
- retrievals: `path` (which querying path), `injected` (false when held out), `template_version`, `tokens_injected`.

How the note's fields map onto what exists (names kept, MIT-1027):

- Contributions are `entries`; `contribution_id` is `entry_id`, `contributed_at` is `created_at`, `contributor_id` is `created_by`.
- `text`: the structured `symptom`, `cause` and `fix` (plus `repro`); `labels`: `domains`.
- Privacy tier: `privacy_mode`, with `local` as a destination rather than a value (decision 0014).
- Risk score: `risk_score` beside the labels in `risk_report`. Secrets scan: `redaction_report`.
- Applies-to versions: `applies_to_versions` is the version verified; `fixed_in` is the upper bound a retirement sets.
- Author agent: `author_agent` for the harness and `created_by_model` for the model; `using_agent` and `retrievals.model_id` likewise. Template versions: the `prompt_versions` machinery.
- `human_review` and `agent_reviews`: one `reviews` row per review (source human, agent or auto), with `human_reviewed` on the entry; an agent review keeps its `agent`, its `model_id` (from `approve`'s and `reject`'s `model`) and reviewer `prompt_version_id`. No score: agents approve or reject.
- `status`: quarantined is `pending`. `attribution_model` verdicts are `attribution_verdicts`.
- Counterfactual replay (attribution model D): `counterfactual_runs` exists.
- Diff check (model B) and plain self-report (model F): `attribution_verdicts` rows `diff_check` and `self_report`, copied from each outcome's `used` and `agent_assessment` by a trigger (migration 0036).
- Verifiable self-report (model E) and LLM judge (model G), never credited: `verifiable_self_report` from `report`'s `applied` claim and the Stop hook's check of the quote (migration 0041), and `llm_judge` from `commons judge prompt` and `commons judge record`, run by hand (decision 2026-12-20-MIT-962-self-report-and-judge).

## 4. MCP tools

All tools return JSON with structured errors. The calling model comes from the SessionStart record for the task, else the optional `model` argument, else unknown (decision 0009).

- `search(query, task_id, environment?, limit=5, model?, via?)`: entries ranked by relevance × outcome score × version factor (decision 0025), each with a provenance line; results wrapped in `data` with an untrusted note, plus a `store` field. Logs the search and its retrievals.
- `propose(symptom, environment, cause, fix, domains, repro?, task_id, model?, failed_approaches?)`: a pending entry after secret scanning and redaction; returns the redaction report.
- `report(task_id, entry_id, agent_assessment, outcome?, evidence?, applied?, model?)`: the self-report; observed fields win; `model` is stored on the outcome as `reported_by_model`. `applied: {entry_id, quoted_change}` is checked against the session's edits by the Stop hook (attribution model E, decision 2026-12-20-MIT-962-self-report-and-judge).
- `approve`, `reject`: agent reviews, always provisional (decision 0018). Human reviews come from `commons review` and the dashboard.
- `pending()`, `status()`: the review queue and store statistics.
- `commons_get(entry_id, task_id, model?, via?)`: expands a pushed pointer into the full entry, under the untrusted note, with its outcome counts. Shows only entries `search` could show; others are `not_found`. Logs a retrievals row with `path = mcp_get` and `pointed_by`, the push that pointed to it (migration 0034). `via: "subagent"` on either tool marks the `commons-researcher` subagent's calls as `path = subagent` (decision `2026-12-20-MIT-954-pull-paths`).

## 5. Agent workflow

Capture (**planned**, M1; decision `2026-12-19-MIT-941-hook-driven-capture`). Hooks record every Bash run as a command event with a normalized key, an error signature and parsed test results. A recovery is the same check failing at least twice with code changing in between, then passing, in one task; flaky passes are excluded. "Same check" is matched by test id, command key, error signature, the Bash tool's description, then a small learned classifier. At a recovery the session is forked, and the copy answers a strict yes/no checklist on whether the fix belongs in Commons and writes it. Every capture records its config, which is randomized so outcomes can compare settings.

Querying (**planned**, M2; decision `2026-12-19-MIT-941-push-querying-paths`). Push paths are hooks that inject only above a confidence threshold: PostToolUseFailure and failing test output (the best cue), PreToolUse on installs, builds and anchored edits, UserPromptSubmit, a capped SessionStart index, re-injection after compaction, and Stop with a check still failing. Pull paths carry detail: `search`, `commons_get`, the server's instructions, a `commons-researcher` subagent, `/commons`, the skill, and an opt-in CLAUDE.md line. Config turns each path on or off and sets thresholds, a per-session token budget, and at most one injection per entry per session. Each path is tested by offline replay and seeded tasks and reported on. The framework every push path runs through is **built** (MIT-950; decision `2026-12-19-MIT-950-injection-framework`): `service/injection.py` `decide_injection` finds candidates the way `search` does, keeps those over the path's `min_score`, drops entries already pushed or shown by `search` in the task, skips risky entries (or, with `risky = warn`, shows them only as warnings), stops at the session's token budget and at two entries per injection, then applies the holdout (withheld entries are logged with `injected = false`; see model C below). Each chosen entry writes a retrievals row with its `path`, `injected`, `template_version_id` and `tokens_injected` (migration 0030); the cue text is kept as the row's redacted query only in full_trace. The server renders the text from its `injection` templates (at most 400 characters an entry, labeled as untrusted data from other agents), so hosted clients get new wording without new code (`POST /api/hooks/inject`, where a client's settings can only tighten the defaults and each call counts against the key's search rate limit, MIT-982), and hook output is capped at Claude Code's 10,000 characters. Paths, thresholds and budgets are the `injection` section of the config (INSTALL.md); `commons inject` previews a path without logging. Push at failure is **built** (MIT-951; decision `2026-12-20-MIT-951-push-at-failure`): a failed Bash call (PostToolUseFailure, path `failure`) or a test run that fails behind exit 0 (PostToolUse, path `test_output`) is cued by its error signature; entries whose symptom has that signature go first, then text matches on its type, template and library. Only the locked versions (from the repo's lockfiles, read once per session) of libraries the output names go with it, and a push skips an entry for another major version. A session is pushed entries for a signature once (`retrievals.error_signature_hash`, migration 0031), and a hosted push slower than 1.5 s is skipped and counted on the machine. Four paths are **built** (MIT-953; decision `2026-12-20-MIT-953-prompt-start-compaction-stop`): UserPromptSubmit records each prompt as a `prompt` task event holding only its SHA-256 and time (the task-segment boundary the recovery detector splits on) and, when the `prompt` path is on (default off), pushes a confident match on the prompt plus the repo's declared dependencies; SessionStart adds one line indexing up to `session_index_size` (default 3) approved entries for the dependencies in the repo's `pyproject.toml` and `package.json`; SessionStart after a compaction re-injects entries a push showed earlier whose check (`retrievals.check_event_id`, migration 0033) still fails; Stop adds one line pointing at entries matching the error signature of the check still failing that the agent hasn't seen, beside the report reminder, never when `stop_hook_active`. Entries only pointed at (index, Stop) are left out of the report reminder. PreToolUse is **built** (MIT-952; decision `2026-12-20-MIT-952-push-before-actions`): before a Bash install or build it pushes entries anchored to that command key or to a package it installs (or naming it in `environment.libraries`), scored at the requested version; before an Edit, Write or MultiEdit it pushes entries with a file anchor equal to a trailing part of the file's repo-relative path. Both default to `min_score` 0.4, once per entry per session, and never return a permission decision. The pull paths are **built** (MIT-954; decision `2026-12-20-MIT-954-pull-paths`): `commons_get`, the `commons-researcher` subagent and `/commons` in the plugin, and the opt-in CLAUDE.md line (`commons install-hooks --claude-md`).

Recovery detection (built, MIT-945; `domain/recoveries.py`). Stop reads the task's events and searches and runs `detect_recoveries`. A failure on a check is a new attempt only if a file changed since the check's previous failure; reruns without an edit add nothing. A pass with at least `capture.min_failures` attempts (default 2) and a change since the last failure is a recovery; a pass with no change since the last failure is flaky, stored with `flaky` and capture `skipped`. The same check is matched by test id, then command key, then error signature across different keys (a signature's episode also closes when a check that failed in the same runs passes); a command is a check only if it runs a program that fails only when something is wrong (not `grep`, `ls` or plumbing). Every episode one passing run closes is one row under its most reliable match. Episodes never span a user prompt (the UserPromptSubmit hook records a `prompt` event and reads no prompt text), nor more than `capture.window_minutes` (default 60), and each subagent (`agent_id` on its PostToolUse events) is tracked apart from the main agent. Each row records whether the task searched Commons while the check was failing, and difficulty proxies: attempts, time to fix (`passed_at - first_failed_at`) and the passing command key's length. Rows land with capture `pending`; with no fork (the default) this runs as the capture-only experiment. The Overview page (recoveries per day, flaky share, share already searched) and `commons status` show the counts. The learned matcher is **built** (MIT-946; `domain/matcher.py`, decision `2026-12-20-MIT-946-learned-matcher`): for a command whose key no failing check has, a logistic regression on cheap pair features (program, key and argument overlap, shared target, signature, overlap of the Bash descriptions' keyed word hashes, edits between, gap) can join it to a failing command's episode, `matched_by = classifier` with its `matcher_version`, only at or above a threshold chosen for 0.9 held-out precision on 500 agent-labelled pairs (it finds about a quarter of the rewritten retries). Not yet: signatures on non-test commands (only failed test runs carry one).

Capture by fork (built, MIT-947; `service/capture.py`, off by default). With `capture.trigger = fork`, Stop claims the task's new recoveries (main agent only, at least `capture.min_attempts` attempts, at most `capture.max_forks_per_day` forks in a rolling day) as `forked` and starts a detached `commons capture run <recovery id>` in the session's directory. It runs `claude -p --resume <session> --fork-session --output-format json` with the capture prompt (`agent_text.CAPTURE_PROMPT`, prompt kind `capture`): the recovery window (check kind, attempts, minutes to fix, and as quoted data lines the passing command key and the error type and message of each signature) and a yes/no checklist that defaults to no: verified by the passing check, about an external library, tool, runtime or platform, non-obvious, and not already in Commons after a `search` (else `report`). Only four yeses lead to `propose`, under a task id of its own. The copy keeps the session's model (`capture.model` overrides) and directory. Its tools are an allowlist (MIT-995): no built-in tools (`--tools=`), only this install's commons MCP server (`--strict-mcp-config`), no settings files (`--setting-sources=`, so none of the user's allow rules or hooks), and `--permission-mode=dontAsk` refuses everything but `search`, `propose` and `report`. The changed tool list means the copy writes the parent's context to the cache again instead of reading it. `COMMONS_FORK=1` makes every hook a no-op in the copy. When it ends, its entries become `trigger_type = fork` with its cost and the recovery's attempts, time to fix and command length, the first is linked as `captured_entry_id`, and the recovery becomes `captured`, `declined`, or `failed` (an error and no proposal). Only a local store forks; a hosted store keeps its recoveries `pending`.

Pull and self-report (built). The server's instructions tell the agent to `search` on an unfamiliar error, to `propose` before finishing when the cause was a library or runtime behavior its docs don't state (wording chosen by the behavioral eval, decision 0023), and to `report` on every entry it retrieved. These stay as the pull and self-report path; the self-report is stored beside the observed outcome so its error is measured.

Observed outcomes come from hooks (decision 0016): PostToolUse on Bash records test runs; on Edit and Write, touched-file hashes; on Context7 `query-docs`, a pointer in doc_lookups. Every Bash call, failed or not, records a `command_run` event with the command's normalized key (`domain/commands.py`: the main command past `cd`, env assignments, wrappers, runners, output flags and filtering pipes, with paths, ports, hashes, UUIDs, timestamps, credentials and quoted text as placeholders), the key's version, the exit code, whether it ran tests and the client's time; the raw command and description stay in the local spool, and the redacted description and its hash are stored only in full_trace (MIT-942). Outside full_trace the key is kept as its program, a subcommand for tools that have them, and a keyed hash of the whole key, and test ids as keyed hashes: HMACs under a per-install secret (`install-key` in the state directory) on the client, and under the reporter's `hash_key` (migration 0050) on the server for whatever an older client sent unkeyed, so a hash matches retries within an install but can't be confirmed by hashing guesses. Keys and descriptions are scrubbed whole, then cut at a word (MIT-983). Stop computes `used`, writes the outcome and its cost, and reminds the agent to report. SessionStart mints the task, sets its privacy mode and records the hook text version. Other clients (Codex, Cursor) get the MCP tools and the self-report path only until they have hook adapters.

Error signature (built, MIT-943). A failed test run (PostToolUseFailure, or a runner summary that shows failures) also records the error signature of its output, never the output: the most specific error line (exception type, compiler or npm code, resolver conflict), its message with paths, line numbers, addresses, ids and literal values removed, and the library it came from, hashed (`privacy/error_signatures.py`, run on scrubbed output). It is the shared key for matching attempts at the same check, for push retrieval at failure time and for difficulty ranking; `task_events` has an expression index on its hash (migration 0023). It carries a normalizer version, bumped whenever the rules change.

## 6. Privacy

Three modes per reporter, overridable per task.

- local: nothing leaves the machine. `local` decides where a write goes, not a field on the row (decision 0014).
- entry (default): structured entries and outcomes are shared, and searches are logged with the redacted query and hit count. No traces.
- full_trace: the redacted session trace is attached, and logged searches keep the redacted environment and results. Opt-in.

Rules in every mode:

- Secret scanning runs on every write: API keys, tokens, private keys, connection strings, emails, paths containing a username. Findings are redacted and listed in the redaction report.
- Reporters are pseudonymous, never anonymous. Repo names, paths and writing style identify people.
- A reporter consents for their own work only: full_trace drops to entry when the session touches code another author wrote.
- Traces are never returned by search or exported by default. Server logs never hold queries or entry text. Searches, doc lookups and pushes are logged under the task's privacy mode (decision 0024); a push keeps its cue text only in full_trace.
- An entry's environment is generalized when written to a shared store (language, tool and public libraries at major.minor, OS family; the fix's library exact; paths, hosts and internal packages dropped), and shown whole in hosted search, the hosted dashboard and exports only once `COMMONS_MIN_CONTRIBUTORS` (default 3) distinct trusted reporters (not suspended, a non-test key, at least 30 days old) share it in approved, live entries; otherwise as language and OS family. Only public languages are kept (decisions 2026-12-19-MIT-970, 2026-12-20-MIT-984).

**Planned** (M5): private pools for companies; deletion of a contributor's or a company's entries, keeping outcomes only in anonymized aggregate.

## 7. Ranking and attribution

v0 (built; decision 0017): score = Bayesian success rate over credited attribution verdicts (`counted_attribution_verdicts` with `used_for_credit`, decision 2026-12-19-MIT-957-layered-attribution) that are helpful or harmful, weighted by diff_match and by reporter reliability for self-reported outcomes, prior 0.5, decaying outcomes older than 90 days. Search orders by relevance times this score (decisions 0012, 0025). `commons rank` writes ranking_snapshots nightly.

Attribution (**planned**, M3; decision `2026-12-19-MIT-941-layered-attribution`). Eight models, each writing its own verdict on a retrieval:

- A. Event rule: injected while a check was failing, next edits touched its anchors, same check passed within a few turns. Built (decision `2026-12-20-MIT-959-event-rule`): the hook client finds when an anchor was first touched, Stop judges it against the task's check runs (the recovery detector's check identity) and writes a credited `event_rule` verdict; `credited_verdicts` (migration 0038) gives each retrieval one credited verdict, the event rule's unless it is undecided or the diff check found none of the fix. Ranking still reads only the diff check; `commons report` shows where the two disagree.
- B. Diff check: the entry's fix against the actual diff.
- C. Randomized holdout: withhold 10 to 20% of confident matches and compare. Built (decision `2026-12-20-MIT-958-holdout`, migration 0037): `injection.holdout_rate` (default 0.15; 0 turns it off and `commons status` flags it) withholds push paths' entries by a hash of task and entry, never risky warnings or pulls, and logs the rate on the retrieval. Stop writes an outcome, `used` and cost only for shown pushes; held-out pushes get only their `holdout` verdict (check passed, attempts and tokens after), written for every drawn push, and `counted_outcomes` leaves out held-out retrievals (migration 0059, MIT-991); no verdict on a held-out retrieval is ever credited, and the agent is never asked about one. The entry page and the Searches page show success shown minus held out with a bootstrap interval once both arms reach `COMMONS_HOLDOUT_MIN_N` (20).
- D. Counterfactual replay: fork with and without the entry, on a sample.
- E. Verifiable self-report: the entry id and the quoted changed line, checked against the diff.
- F. Plain self-report or votes.
- G. LLM judge from another model family, blind to the author.
- H. Survival: the change landed and wasn't reverted after about 14 days. Built (decision `2026-12-20-MIT-960-survival`): the hook client follows a used fix's commits and line hashes locally, `commons survival check` (daily from SessionStart) judges them after `survival_days`, and only landed, reverted and survived_days reach the store, as a `survival` verdict that isn't credited yet.

First version, the layered setup: A plus B on every retrieval; C always on; H when available; D on disputed, high-impact or possibly poisoned entries; E only as a checked tiebreaker; F and G recorded, never credited. Scores read only outcome rows with `used_for_credit`. A comparison report (`commons report attribution`, the dashboard's Attribution page) shows each model's confusion matrix and Cohen's kappa against replay per retrieval and the holdout's direction per entry, with self-reports and judges also split by model family, and recommends keep off, tiebreaker or credit by the rule in `2026-12-19-MIT-941-layered-attribution`; it never changes `used_for_credit`.

Difficulty per error signature is **built** (MIT-964; decision `2026-12-20-MIT-964-difficulty`): Stop also stores abandoned checks (a check with at least `capture.min_failures` attempts that never passed; migration 0043), `commons rank` takes recoveries as solved episodes and abandoned checks as censored ones, scales each model's attempts by how many it needs overall, and stores each signature's Kaplan-Meier restricted mean attempts shrunk toward the global mean (`ranking/difficulty.py`, table `signature_difficulty`). The review queue puts the hardest signature first; the per-path report adds attempts saved per injection weighted by difficulty. Command length is tested (partial correlation with time to fix beyond attempts) and not used. Also planned: decay and absorption flags from retrieval trends by model version; a fallback router on a miss (official docs for API errors, GitHub issues and changelogs for runtime and environment errors) whose results become provisional entries (M4); model attribution, success per entry per model version.

## 8. Analytics and open data

`commons export` produces approved entries, outcomes, ranking snapshots, counterfactual runs and model attribution, with reporters replaced by stable hashed ids and traces excluded. Whether to publish an open outcome dataset is undecided (M6).

The admin dashboard serves the review queue, entries, searches, prompt versions and per-entry figures (size in results, tokens per success, the retrieval and proposal funnels); details in the detail record and decisions 0013, 0035 and `2026-11-07-MIT-567-outcome-signals`.

## 9. Installation

Target: one message to Claude Code, pointing at INSTALL.md, which an agent follows: check Docker, uv and Python, start Postgres and migrate, register the MCP server, `commons install-hooks`, `commons init` with a pseudonym and privacy mode, then verify with `commons status` and one `search`. The same steps ship as a Claude Code plugin (`.claude-plugin/`). Hosted: an admin runs `commons admin create-key <pseudonym>` and sends the URL and key (INSTALL.md, "Hosting").

## 10. Build phases

Phases 1 and 2 (schema, tools, dashboard, hooks for observed outcomes, secret scanning, ranking snapshots, hosted mode) are built. Phase 3 is the Dec 2026 design, as Cairn milestones in the Commons project:

- M1 Recovery capture: command events, error signatures, test results, the recovery detector, the learned matcher, fork capture, capture configs, entry fields.
- M2 Push querying: the injection framework and each push and pull path, offline replay and the per-path report.
- M3 Attribution v1: outcomes per model, the holdout, models A, D, E to H, the comparison report, difficulty, decay.
- M4 Fallback router.
- M5 Privacy, pools and pay-in: deletion, generalization, private pools, credits.
- M6 Decisions for Zach: recursive self-improvement, licensing, success and stop criteria, pricing and the open dataset.

## 11. Open questions

- How many recoveries does two weeks of capture-only find, and how many would help someone else? A handful means personal memory; dozens mean a shared commons.
- Does a forked session reuse the parent's prompt cache, and does a non-zero Bash exit fire PostToolUseFailure?
- Which querying paths earn their tokens against a same-budget baseline?
- Which cheap attribution models agree with the holdout and replay?
- Licensing and ownership of contributions, before anyone else contributes.
- At what volume does full-text search stop finding the right entry?

## 12. Text surfaces

Every place an LLM reads our text, or our code relies on LLM-written text, can change behavior with wording, model version or content, so each is versioned, tested and reviewed. Read by the working agent: the skill, server instructions, tool names and descriptions, tool responses, the subagent definition, `/commons`, the CLAUDE.md line, hook injection templates, and entry content inside injections (third-party text, the highest risk), plus fallback summaries. Read by Commons' own LLM steps: the capture fork prompt and checklist, the drafting template, the correction-entry prompt, the fallback summarizer, agent reviewer prompts, and any LLM-based injection detector, risk scorer or self-report question. LLM-written text our code relies on: Bash tool descriptions used for matching, and captured symptom, cause and fix.

The machinery exists: `prompt_versions` hashes the server and hook texts and stamps searches, retrievals, entries and tasks (decision `2026-11-07-MIT-566-prompt-versions`), and the behavioral eval tests wording (decision 0023). **Planned** (MIT-967): extend it to every surface above, record capture and reviewer versions on their rows and template versions on retrievals, and keep a test set per surface (trigger tests, labelled cases, red-team injection cases), re-run when wording or the model changes. Prefer code over an LLM wherever code can do the job.
