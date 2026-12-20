# Pull paths: commons_get, the researcher subagent, /commons and the CLAUDE.md line
Status: Proposed
Date: 2026-12-20

Context: Pushed entries are one clipped line ending in `commons_get("<id>")` (decision
`2026-12-19-MIT-950-injection-framework`). The design (Agent Commons Project note, section 14,
"Paths where the agent asks") also lists a subagent, a slash command, the skill and an opt-in
CLAUDE.md line, each to be measured as its own path.

Decision:
1. `commons_get(entry_id, task_id, model?, via?)` is an MCP tool. It returns the entry as
   `search` shows a hit (symptom, environment, cause, fix, repro, provenance line) plus its
   outcome counts, under the untrusted note. It shows only entries `search` could show;
   pending, rejected and deleted ones are `not_found`. It counts against the search rate
   limit.
2. Each call writes a retrievals row with `path = mcp_get`, no query, the server's prompt
   version and `tokens_injected` set to the entry's size. Migration 0034 adds
   `retrievals.pointed_by`: the latest injected push of that entry in the same task by the
   same reporter, or NULL. The per-path report can then tell followed pointers from ignored
   ones.
3. The subagent marks its calls with an optional `via: "subagent"` argument on `search` and
   `commons_get`; their rows get `path = subagent`. Claude Code tells an MCP server nothing
   about which agent called it, and plugin subagents can't carry their own MCP config, so an
   argument is the only marker the server sees. Its description says to leave it unset.
4. The plugin ships `agents/commons-researcher.md` (search, `commons_get`, read-only file
   tools; at most 5 lines back) and `commands/commons.md` (`/commons [text]`: the argument,
   else the last failing error, else ask). `/commons` searches log as `search`: the retrievals
   check has no value for it, and a person typing it is rare enough to leave unsplit. Eval
   skill sessions copy only the manifest and the skill, so each pull path is measured alone.
5. `commons install-hooks --claude-md` adds one marked sentence (`agent_text.CLAUDE_MD_LINE`)
   to the `CLAUDE.md` next to the settings file; `--remove-claude-md` removes it. A second add
   refreshes the block in place; text outside the markers is never touched. Never by default.
6. Versioning: `commons_get`'s description and arguments are part of the `server` version.
   The subagent, the command and the CLAUDE.md block are versioned like the skill: by git and
   `docs/text-surfaces.md`, since no client reports them.

Consequences: `search`'s schema gains `via`, so the `server` prompt version changes. Failed
approaches arrive in the entry with their own ticket (`MIT-949`), which adds them to the hit.
The server's instructions don't mention `commons_get`; adding a line there is a new eval
variant, since `baseline` stays byte-identical.
