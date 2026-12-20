# PROGRESS.md

A short summary only. The task list is Cairn (since 2026-12-19, decision
`2026-12-19-MIT-940-cairn-task-list`): one "Commons" project holds Zach's tickets and the
agents' child tickets. The Linear history below is kept as it was. The orchestrator's docs coder rewrites this at
the end of each feature branch.

## Last run: 2026-12-19 to 2026-12-20 (`feature/eval-setup`)

The Dec 2026 design (DESIGN.md v0.2, MIT-941) built as Cairn milestones M1 to M5, on one
working branch. Push paths ship on (the prompt path off; the SessionStart index off on hosted
stores) with a 15% holdout. Capture by fork, replay and the fallback's Context7 source are
off. Of the new attribution models only the event rule is credited, and ranking scores are
unchanged: they still come from the diff check. Migrations 0022 to 0059 (with gaps).
Decision records `docs/decisions/2026-12-19-*` and `2026-12-20-*`: Accepted are `MIT-940`
(Cairn), `MIT-944`, `MIT-946`, `MIT-957`, `MIT-959`, `MIT-960`, `MIT-961` and `MIT-962`; the rest
are Proposed and wait on Zach.

### Workflow and design (`MIT-940`, `MIT-941`, `MIT-981`, `MIT-990`)

Cairn replaces Linear: `cairn_guard` and `record_issue` keep agents to their own issues and
claimed For AI tickets, and `taskapp` writes through Bash get the same checks. DESIGN.md v0.2
(within its 2,500 words) plus the three Proposed records for capture, push paths and layered
attribution; v0.1's field detail lives in `2026-12-19-MIT-941-design-v0-detail`.

### M1 Recovery capture

- Every Bash run is a `command_run` event with a normalized command key (`MIT-942`); failed
  test runs carry an error signature (`MIT-943`) and per-test ids (`MIT-944`).
- Stop detects recoveries: the same check fails, code changes, then passes, matched by test
  id, command key, signature, or the learned matcher for rewritten retries (`MIT-945`,
  `MIT-946`; 500 agent-labelled pairs, spot-check welcome).
- Capture by fork at a recovery (`capture.trigger = fork`, off by default, local store only):
  a forked session with only commons `search`, `propose` and `report` decides whether to
  propose (`MIT-947`, `MIT-995`). Capture settings are recorded per task and entry and can be
  randomized per session; Overview shows a "Capture configs" table (`MIT-948`).
- Entries gain `error_signature_hash`, `anchors`, `failed_approaches`, `attempts`,
  `time_to_fix_seconds`, `command_length`, `source` and `trigger_type`;
  `commons admin backfill-anchors` (`MIT-949`).

### M2 Push querying

- The injection framework: config, token budget, server-owned templates (prompt kind
  `injection`), per-retrieval logging of path and tokens (`MIT-950`), with a hosted rate limit
  and client settings that can only tighten (`MIT-982`).
- Push paths: failure and failing test output by error signature with lockfile versions
  (`MIT-951`); before installs, builds and edits to anchored files via a PreToolUse hook
  (`MIT-952`, `MIT-998`); prompts (off), the SessionStart index, compaction re-inject and the
  Stop pointer (`MIT-953`).
- Pull paths: the `commons_get` tool, the `commons-researcher` subagent, `/commons`, the
  skill's push section and an opt-in CLAUDE.md line (`commons install-hooks --claude-md`)
  (`MIT-954`).
- `tools/replay_injections.py` replays transcripts through the framework offline; the
  Querying paths page and `commons report [--json]` give per-path figures (`MIT-955`).
- The fallback router: on a miss, GitHub issues, release notes or Context7 docs, summarized
  by Haiku as untrusted text; off without `ANTHROPIC_API_KEY` (`MIT-966`).

### M3 Attribution v1

- `attribution_verdicts`: one verdict per model beside each outcome (`MIT-957`). Models:
  event rule A, credited beside the diff check through `credited_verdicts` (`MIT-959`);
  replay D on a sample, off by default (`replay.max_per_day = 0`) (`MIT-961`); verifiable
  self-report E, self-report F and LLM judge G, never credited (`MIT-962`); survival H from
  a daily git check, hardened against repo config, promisor fetches and others' repos
  (`MIT-960`, `MIT-985`, `MIT-997`).
- The randomized holdout: 15% of pushes withheld, judged by a `holdout` verdict, with no
  counted outcome (`MIT-958`, `MIT-991`); per-entry and per-path effect estimates.
- `commons report attribution` and the Attribution page compare each model against replay
  and the holdout (kappa) and recommend keep off, tiebreaker or credit; nothing acts on it
  (`MIT-963`).
- Decay, absorption and dormancy flags in `status`, `commons report` and the Entries page
  (`MIT-965`).

### M5 Privacy, pools and pay-in (privacy part)

- Text surfaces are registered in `docs/text-surfaces.md`, snapshotted
  (`server_texts.json`) and red-teamed against `injection_cases.json` (`MIT-967`).
- Deletion: `commons delete-mine`, the /mine Delete buttons, `commons admin delete-reporter`
  and `replay-deletions`; text is erased, aggregates stay; aliases go only when the deleted
  entry supplied them, and deleted entries are hidden everywhere (`MIT-968`, `MIT-989`).
- Shared environments are generalized, and shown whole only once 3 trusted reporters' live
  entries share them; `commons export`; `commons admin refresh-packages` (`MIT-970`,
  `MIT-984`).
- Command keys outside full_trace keep only program and subcommand plus an HMAC; every hash
  is keyed; credentials become placeholders (`MIT-983`). Hosted push cues, dependency specs,
  error signatures and edit paths follow the privacy mode (`MIT-994`). Model names are kept
  to an id's shape (`MIT-987`).

Open from this run: `MIT-964` (difficulty ranking, PR #213) and `MIT-992` (fallback privacy
gate, PR #218) are still in review. Small gaps, each a possible ticket: `status` returns
`top_entries[].symptom` outside `data` with no untrusted note; `test_run.command`,
`file_change` path and content hashes and `prompt_sha256` are still unkeyed or sent in every
mode; the fallback can write two entries for one signature under a race; failed approaches
don't travel with `commons import`; the event rule sees no failing check in the config
scenarios (agents search first); hosted failure pushes in entry mode search on the error
type alone until entries can be looked up by signature hash.

## Previous run: 2026-11-07 to 2026-11-08

One integration branch (`final/integration`) carries the setup and the seven features below,
merged in this order. Nothing production agents see has changed except that `/commons:record`
is now offered by default (decision 0034, owner 2026-11-08); the shipped text (`baseline`) is
byte-identical.

### Setup (`MIT-580`, `chore/agent-orchestration`)

Agent roles (`.claude/agents/`), Linear and Bash guard hooks (`tools/agent_hooks/`),
`.env.agent` and `scripts/` for data isolation, rulesets on `main` and `feature/**`. Record:
`docs/decisions/2026-11-07-MIT-580-agent-orchestration.md`. The guard was hardened twice after
the features branched (foreign issue IDs in GitHub text, config and text it can't read); the
integration branch carries the hardened version everywhere.

### Queue badge (`MIT-575`)

Every "awaiting review" count on the dashboard and in `status` uses the review queue's own rule
(`store.reviews.IN_QUEUE`), so the numbers match the queue. Entries that went live
provisionally without review have a "live without review" filter under Entries, linked from
the queue page, and "Your entries" marks them "unreviewed" (`MIT-594`).

Open: on the hosted dashboard, contributors with only an agent key get a 403 on the
`/entries/<id>` links from /mine (decision 0035); the Entries dropdown filter does not default
to newest; `insights.duplicate_flags` keeps a looser "awaiting" definition (harmless); entries
confirmed by outcomes still show "unreviewed".

### Context7 lookups (`MIT-564`)

- The PostToolUse hook records each Context7 `query-docs` call as a pointer in `doc_lookups`
  (migration 0020): library id and version, and the redacted query only in full_trace.
  `commons install-hooks` writes the anchored matcher, and `commons doctor` warns when
  installed hooks miss it (`MIT-622`).
- Lookups follow corrections and retention like searches (migration 0021, an amendment to
  decision 0033). The Searches page shows Commons misses next to lookups (`MIT-623`).
- Hosted `session-start` returns the task's `privacy_mode`; the client keeps it with the
  session binding and sends a lookup's query only in full_trace (`MIT-631`).
- Record `docs/decisions/2026-11-07-MIT-564-context7-fallback.md`, Status: Proposed, with the
  fallback on a miss (`MIT-632`). Nothing an agent sees has changed.

Open: no real Context7 payload has been seen (the hook was built from the tool schema and
Claude Code's documented fields); the first real session should confirm a `doc_lookups` row
with the expected `library_id` and `version`. Zach decides the eight proposed items in the
record; the wording ones need an eval.

### Prompt versions (`MIT-566`)

Record `docs/decisions/2026-11-07-MIT-566-prompt-versions.md` (Proposed); DESIGN.md §3
`prompt_versions` and §5 SessionStart.

- `search` and `propose` record the server prompt version they were served under
  (`prompt_versions`, migration 0017; `prompt_version_id` on searches, retrievals, entries)
  (`MIT-606`).
- The dashboard Prompts page, the Prompt column on entry pages, `commons prompts` (`MIT-607`).
- `tool_call` log lines and `tools/call` spans carry `prompt` (12 hex) (`MIT-608`).
- SessionStart records the hook-text version on the task (`prompt_versions.kind` `hooks`,
  `tasks.hook_prompt_version_id`, migration 0018); hosted clients send only `prompt_hash`, and
  the server labels it from `RELEASED_HOOK_TEXTS` or `unrecognized` (`MIT-609`).
- Seeds and imports are left out of the prompt-version figures (`MIT-633`).
- With `/commons:record` on by default, the shipped server label is
  `baseline:<wording>+record`; the record prompt is among the hashed surfaces.

Open: `tools/demo_data.py` writes no prompt versions, so `/prompts` on the demo database shows
only the "before versioning" line; on the hosted dashboard the entry page's prompt hash links
to `/prompts`, which a review key can't open (403); `domain/prompts.py` comments
`PromptVersion.hash` as 64 hex characters, but an unrecognized hook version holds 12; test
keys' tasks record no hook version, because `tasks` has no `excluded` flag (a schema decision
if verifiers need theirs).

### Commons misses (`MIT-595`)

The behavioral eval can measure misses on configuration work with no failing test and no error
text. `baseline` is byte-identical; `join` and the invite still install no skill.

- Two no-test scenarios, `config-app-overwrites` and `config-default-wins`, plus a known-entry
  variant of each. Scenarios can carry their own task, an outcome check and a local app
  (decision 0023, addition) (`MIT-597`).
- `agent_eval.py run --skill` loads the plugin's skill with `--plugin-dir`, without the
  plugin's duplicate hooks (`MIT-624`).
- Five unshipped wording variants (`search-surprise`, `own-mistake`, `lesson-also-propose`,
  `propose-example`, `combined`) and a refreshed skill (`MIT-625`).
- The skill's and the drafted example's worked examples name no scenario's cause;
  `test_no_example_names_a_scenarios_cause` enforces it (`MIT-635`).
- `/commons:record` is offered unless `COMMONS_RECORD_PROMPT=off` (`MIT-650`; decision 0034
  note).

Open: no real session has run on this work. First the one-session checks in
`docs/eval/README.md` (each no-test scenario once, transcript read before it counts; the
`--skill` smoke run), then the measured batches per Zach's answer on `MIT-598`.

### Commons gaps (`MIT-567`)

Records `docs/decisions/2026-11-07-MIT-567-kill-criterion.md` and
`docs/decisions/2026-11-07-MIT-567-outcome-signals.md` (both Proposed); notes in 0025, 0026
and 0029; DESIGN.md §3, §7 and §8; INSTALL.md "Hosting".

- The Stop hook records each retrieval's cost (`outcomes.tokens_in`, `tokens_out`,
  `wall_clock_seconds`), locally and through the hosted hooks API (`MIT-600`); eval sessions
  record tokens and the summaries print the median per passing session (`MIT-601`).
- Retrievals log the three factors of their score (migration 0019) (`MIT-602`).
- `commons admin rescan [--apply]` reruns the risk scanner over every entry search can return
  (`MIT-604`, `MIT-636`); restoring an entry rescans it (`MIT-642`).
- The dashboard shows each entry's size in search results, tokens per success and the median
  tokens when it worked and failed (`MIT-610`); the entry page's retrieval funnel and
  relevance column and "Found, not used" on Searches (`MIT-611`); the Overview's proposal
  funnel and approved-entry use, `commons admin relevance-candidates` (`MIT-612`).
- Human-approved entries that keep failing go back to the queue at the next `commons rank`
  (decision 0026, amended); the Entries page lists failure rates with how many more failures
  reopen each (`MIT-649`). A reopened entry is unreviewed and so in the queue under `IN_QUEUE`.

Open: the 20-task run of the kill criterion waits on Zach's choices in its record. Small gaps,
each a possible ticket: `store/entries.py` imports search's private `_SEARCHABLE`; the
`cli_on_db` fixture is duplicated in `test_safety.py` and `test_cli.py`; the token columns
are int4, so sums are clamped at 2^31-1; retrievals have no `search_id`, so searches and
retrievals are matched on four shared columns; store queries name the seed reporter as the
literal `'agent-commons-seed'`, and that pseudonym is not reserved.

### Swarm research (`MIT-582`)

- Provenance's "success S/N when used" counts only used outcomes with a known result, as
  ranking does; the `status` tool's top entries and `commons status` use the same count
  (`MIT-587`).
- Review queue: each likely duplicate shows its cause and fix beside the proposal's; an entry's
  page lists the entries a reviewer kept distinct from it (`MIT-586`).
- Searches page: "Full result sets" and "Use by rank" (share used per rank 1, 2, 3, 4+)
  (`MIT-590`).
- Proposed decisions, not built: `2026-11-07-MIT-582-evidence-counts-in-search.md` (counts in
  the provenance line instead of a rate, behind an eval; `MIT-588`) and exploration in search
  ranking (`MIT-591`).

Open: Zach decides whether to run the evidence-counts eval (condition `evidence-counts`,
scenario `known-wrong-entry`). The two Searches figures need a month of data before they say
whether `limit=5` cuts off useful entries or agents only use the top result.

### GitHub tasks (`MIT-565`)

Record `docs/decisions/2026-11-07-MIT-565-github-task-arms.md`; `docs/eval/README.md`.

- GitHub task records, materialization and `check` (`MIT-615`).
- Eval arms (Commons+Context7, Context7, Commons, blind) with tokens, retrievals and the
  agent's patch; a session that didn't get its arm's MCP servers is errored (`MIT-616`).
- The experiment store, counterfactual pairs and the `compare` report (`MIT-617`).
- Patch capture reads nothing outside the project; the ledger keeps a scrubbed excerpt
  (`MIT-645`).
- Merged with commons-misses and commons-gaps: one `Result` (skill, arm, tokens, duration,
  retrievals, patch), one token helper (`session_usage`), `check` handling GitHub tasks,
  no-test tasks and written scenarios.

## Next

- Zach reviews the `feature/eval-setup` PR into main. The Proposed records from both runs stay
  Proposed until he accepts them (`MIT-974` collects that decision).
- M4 and the rest of M5 are not built: private pools (`MIT-969`) and the credits ledger
  (`MIT-971`). M6's decisions wait on Zach: licensing (`MIT-973`), success and stop criteria
  (`MIT-974`), pricing and defaults (`MIT-975`); `MIT-972` (recursive self-improvement) is a
  deliberation.
- Before turning anything on: run `commons admin backfill-anchors --apply` on each store,
  watch the per-path report and the holdout for a few weeks, then use `commons report
  attribution` to decide which models to credit. Capture by fork, replay and prompt pushes
  stay off until then.
- `MIT-980`: the nightly backup fails at Apply retention, because production never got the
  Nov 8 deploy; production also needs these migrations (the deletion drill fails until 0047).
- The eval runs from the previous run, in order: one-session checks, then measured batches.
- Standing items: telemetry destination for production (decision 0037); T43 leftovers
  (`setup-backup-keys.sh`, the first nightly backup and a `drill=true` run; alerts not
  fire-tested); a retention policy for `searches` and call-log lines (decision 0024);
  DESIGN.md §11's questions answered by data later. Hook adapters for Codex CLI and Cursor
  are `MIT-976` (Someday). Older notes are in `git show fe1a155:PROGRESS.md`.

## Open questions

- `MIT-640`: settled 2026-11-08; the hold-out `real-whenever-ignore-dst` was retired and
  replaced by `real-polars-explode-empty`, so `baseline` stays byte-identical.
- `MIT-644`: reopening entries that become approved with findings no human has reviewed
  (decision 0026's amendment covers failures only).
- The learned matcher's labels are agent-made (rubric v1); Zach may want to spot-check them.
- Survival's git calls use literal argv and environment config rather than a per-file S603
  ignore; a narrow ignore would be a rule exclusion, so it waits on Zach if he prefers it.
