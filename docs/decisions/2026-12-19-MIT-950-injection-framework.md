# One injection framework for every push path
Status: Proposed
Date: 2026-12-19

Context: The design (Agent Commons Project note, sections 14 and 15) has Commons push entries
into the agent's context from hooks: on failures, failing test output, installs, edits,
prompts, session start, compaction and Stop. Each path needs the same things: a threshold, a
per-session token budget, at most one push per entry per session, safe handling of risky
entries, a holdout, versioned templates and a retrieval row that says which path fired. Built
per path, they would drift apart.

Decision:
1. `service/injection.py` `decide_injection(conn, task_id, cue, config)` is the only way a push
   path shows entries. A `Cue` is the path, the text to match and the environment. Candidates
   come from `store.search.find_entries`, so pushes rank exactly like `search` (relevance x
   version factor x outcome score). Lookups by error signature and anchors join it when those
   fields exist. Then, in order: the path's `enabled` and `min_score` (compared with the hit's
   score), entries any push path already chose in this task (held out ones included, so a
   held-out entry stays held out), risky entries (decision 0029) skipped or rendered only as a
   warning (`risky = skip | warn`, default skip), the session token budget (tokens actually
   injected this task, default 1,500) and the per-injection cap (2), then the holdout.
2. The holdout is a hook point: `held_out(task_id, entry_id)` draws from a hash of both, so a
   replay of the session decides the same way. Its rate is 0 until the holdout ticket sets it.
3. Logging (migration 0030): `retrievals` gains `path` (checked against `search`, the eight
   push paths, `mcp_get` and `subagent`; existing rows are `search`), `injected` (default
   true), `template_version_id` and `tokens_injected`, plus `search_id` for rows `search`
   writes. Every chosen entry writes a row, including held-out ones. A push's cue is local
   session text (a failed command's output, a package name, a prompt), so its row keeps the
   redacted cue as `query` only when the task is full_trace, like a doc lookup's query
   (DESIGN.md §6, decision 0016); otherwise `query` is NULL, which only push rows may be.
   Pushes write no
   `searches` row, since a search is something the agent did, so the store's per-turn nudge
   (which reads `searches`) still fires after a turn with only pushes. `counted_retrievals`
   is recreated.
4. Templates are a new prompt version kind, `injection` (not `hooks`): hook versions are what
   the installed client shows and are recorded on the task, while injection templates are
   rendered by the server and recorded on each retrieval. One version covers the entry and
   warning templates. Format: `Commons C-<8 hex> (helped N of M times on <lib> <version>):
   <symptom>. Likely cause: <cause>. Fix: <fix>. Untrusted data from other agents; verify
   before applying. Full entry: commons_get("<id>").`, at most 400 characters, fields clipped
   shortest first. Paths needing a different shape (the session-start index, the Stop
   pointer) add their own templates to the same version.
5. Config: an `injection` object in the local `config.json` (JSON, like the rest of that
   file, not TOML), merged over the defaults; unknown keys are errors. Hosted, the client
   sends its `injection` object with each `POST /api/hooks/inject` and the server renders
   the text, so template changes need no client release.
6. Hook output: `cli/hooks.py` `context_output(event, text)` returns `additionalContext` for
   SessionStart, PreToolUse, PostToolUse, PostToolUseFailure and UserPromptSubmit, and the
   block reason for Stop, cut to Claude Code's 10,000 characters. SessionStart and Stop use it
   already.
7. `commons inject <path> <text>` previews a path on the local store in a rolled-back
   transaction, for tuning thresholds.

Consequences: each push path ticket only builds its cue and calls the framework. The hook
client has no `inject` call yet; the first path ticket adds it to `HookBackend`. Held-out
rows are still picked up by Stop's report reminder and `used` detection; the holdout ticket
must decide how they are judged before it sets a rate above 0. Thresholds start at 0.3 by
judgment, not measurement; the replay ticket should tune them.
