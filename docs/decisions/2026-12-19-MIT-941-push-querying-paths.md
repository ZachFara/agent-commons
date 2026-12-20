# Querying paths: push at cued moments, pull for detail
Status: Proposed
Date: 2026-12-19
Source: Zach's note "Agent Commons Project" §2 step 4, §14 (Querying) and §17 (Retrievals);
companion notes "Curia and Commons Trigger Design" §3 ("Reading") and "Agent Instruction
Injection Points".

Context: Querying today is pull only: the server's instructions ask the agent to call `search`
(decision 0015). Agents rarely look things up on their own and can't reliably tell when they
need help ("Delivery, Not Storage", arXiv 2607.20972). The moment help matters most, a command
that just failed, is one hooks can see.

Decision:
1. Code-triggered paths are the backbone. Each is a Claude Code hook that searches and injects
   only above a confidence threshold, or nothing:
   - PostToolUseFailure on a failed command: the top 1 or 2 fixes for its error signature (the
     best cue).
   - PostToolUse on test output: the same, when tests fail though the command succeeded.
   - PreToolUse on installs and builds: known gotchas for that package and version.
   - PreToolUse on edits: entries anchored to the file or config being edited.
   - UserPromptSubmit: only a confident match on the prompt plus repo context.
   - SessionStart: a short, capped index of titles for this repo's dependencies, or nothing.
   - SessionStart after compaction: re-inject only entries that were in use.
   - Stop: one line pointing to matching entries when a check is still failing.
2. Agent-triggered paths carry detail: the MCP tools (`search`, and a new `commons_get` that
   expands a pushed pointer into the full entry), the server's instructions (one factual line),
   a `commons-researcher` subagent, a `/commons` slash command, the skill, and an opt-in
   CLAUDE.md line, never added silently. `propose` and `report` stay as the pull and self-report
   paths.
3. Injection format: short, labelled as data, with an id and its record, for example "Commons
   C-41 (helped 7 of 9 times on lib 3.x): error X is caused by Y; fix: Z." Only approved
   entries are injected, always as quoted data with a source label (DESIGN.md §1, principle 2).
4. Config: each path on or off, a confidence threshold per cue, a token budget per session
   (injection stops once it is spent), at most one injection per entry per session, and the size
   of the start index. Defaults: failure, install and Stop paths on; the start index small or
   off; skill and MCP tools always available.
5. Every injection is a retrieval row with its `path`, `injected` (false when held out),
   `template_version` and `tokens_injected`, so each path is measured like the rest.
6. Testing: replay logged hook events and transcripts offline through the matching code to see
   when each push path would fire, what it would inject and what it costs; run seeded tasks with
   `claude -p` and one pull path on at a time to measure trigger rate, relevance, tokens and pass
   rate; report per path how often it fired, how often it helped and its net tokens, so on/off
   decisions rest on evidence. Paths that cost the agent nothing (a status line, cost-lens) are
   options, not defaults.

Consequences: delivery no longer depends on the agent choosing to search, and the per-path
report says which paths earn their tokens. Every injection template becomes a text surface
(DESIGN.md §12) whose framing decides whether the agent treats it as data or as an order, so
each is versioned and red-teamed. Injections cost context in every session; the token budget
and thresholds bound it, and "Are Online Skill and Memory Modules Always Worth Their Tokens"
says the benefit must be shown against a same-budget baseline. Built in milestone M2 (Push
querying).

Update (MIT-950): the framework every push path shares is built; see decision
`2026-12-19-MIT-950-injection-framework`. Templates are a new prompt version kind, `injection`
(rendered by the server, recorded on each retrieval as `template_version_id`). The config is an
`injection` object in `config.json`: per path `enabled` and `min_score`, plus
`session_token_budget`, `max_entries_per_injection`, `once_per_entry_per_session` and `risky`
(INSTALL.md). Migration 0030 adds `path`, `injected`, `template_version_id`, `tokens_injected`
and `search_id` to `retrievals`, and lets push rows leave `query` empty outside full_trace.
The per-path hooks are still to build.

Update (MIT-954): the pull paths are built; see decision `2026-12-20-MIT-954-pull-paths`.
`commons_get` logs `path = mcp_get` and links to the push that named the entry; the
`commons-researcher` subagent marks its calls `path = subagent`.
