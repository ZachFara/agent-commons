# Push at prompts, session start, compaction and Stop
Status: Proposed
Date: 2026-12-20

Context: Decision `2026-12-19-MIT-941-push-querying-paths` lists eight push paths and
`2026-12-19-MIT-950-injection-framework` builds what they share. These four are the
lower-precision ones (Agent Commons Project note, section 14), plus the prompt boundary the
recovery detector needs (section 8: "a new user prompt starts a new task").

Decision:
1. UserPromptSubmit is a new hook (`commons hook user-prompt-submit`, installed by
   `install-hooks`; `doctor` warns when it is missing). Every prompt records a `prompt` task
   event holding only the prompt's SHA-256 and the client's time (migration 0033), in every
   privacy mode: the task-segment boundary. When the `prompt` path is on (default off, min score
   0.5), the redacted prompt and the repo's declared dependencies are the cue; like every push,
   the row keeps the cue only in full_trace. A path that is off sends nothing, so a prompt's text
   never leaves the machine unless the user turned the path on.
2. SessionStart (not after a compaction) adds one line: up to `session_index_size` (config,
   default 3, 0 = off) approved entries whose `environment.libraries` names a dependency in the
   repo's `pyproject.toml` (`[project] dependencies`) or `package.json` (`dependencies`,
   `devDependencies`), best outcome score first, as ids with their symptom clipped to 80
   characters. The repo is the payload's `cwd`. `SESSION_START` and the hook version are
   unchanged: the index is an `injection` template, rendered by the store and versioned on each
   retrieval, so `hook_texts.json` needs no new capture.
3. Each push row can name the failing check that cued it: `retrievals.check_event_id`, the
   command_run event of that check's failed run, resolved from the cue's `check` (the command
   key; hosted clients send it beside the query). After a compaction, SessionStart re-injects
   the entries pushed in full earlier in the task whose check's latest run still fails and
   which are still approved, under the path's limits, with no once-per-session rule.
4. At Stop the store finds the check whose latest run failed most recently, and uses its run's
   error signature (`error_type` and `message_template`, which MIT-943 adds to failed command
   runs) as the cue. Only entries the task has not retrieved by any path qualify. One line,
   "Commons has N entries for the error still failing: <ids>. commons_get(id) shows one.", is
   appended to the report reminder or nudge. With `stop_hook_active` nothing is pointed at or
   logged. Once named, an entry is retrieved, so the pointer never repeats.
5. Entries only the index or the Stop pointer named are left out of Stop's report reminder:
   the agent saw an id, not a fix. `used` is still judged for them.

Consequences: until MIT-943 puts error signatures on command runs the Stop pointer never fires,
and until MIT-951 passes `check` on failure pushes nothing is re-injected after a compaction;
both start working without changes here. The index reads declared specs, not installed
versions; the lockfile reader the failure path builds should replace it. Entry signatures
(MIT-949) would let Stop match by hash before text.
