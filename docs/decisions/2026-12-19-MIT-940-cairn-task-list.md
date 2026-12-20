# Cairn replaces Linear as the agents' task list
Status: Accepted (Zach's request, 2026-12-19)
Date: 2026-12-19

Context: Zach moved the Commons tickets from Linear to Cairn, his own task app (one project,
"Commons", keys `MIT-<n>`, reachable through its MCP server as `mcp__cairn__*`). The agent
workflow from `2026-11-07-MIT-580-agent-orchestration.md` still read and wrote Linear: two
projects (Zach's read-only "Commons", the agents' "Commons Agent Project"), a Linear guard
hook, and Linear's GitHub integration moving tickets when PRs opened and merged. An
orchestrator started after the move would not see the Cairn tickets.

Decision:
1. Cairn is the task list; agents never use Linear. Linear's MCP tools are denied in
   `.claude/settings.json`. Older decision records keep their Linear history.
2. One Cairn project, "Commons", holds everything:
   - Zach's tickets labelled For AI in Backlog, Next or Delegated are workable. Agents never
     change his tickets, except moving one they work on to In Progress and commenting on it
     (the PR link when done).
   - Agent tickets are children of Zach's ticket (`parent_id`), labelled By AI and For AI;
     agents create and move them (Next, In Progress, In Review, Done, Canceled).
   - Each worked ticket gets one child "Final: MIT-<n>" ticket, moved to In Review when the
     working branch's PR into main opens.
   - "Question: ..." tickets go to Inbox, labelled By AI, with a `related` relation to the
     ticket that raised them. Agents run `similar_issues` before filing anything (Cairn's
     `guide`).
3. `cairn_guard` replaces `linear_guard.py`; its history before this change sits under the
   old path (`git log -- tools/agent_hooks/linear_guard.py`). It runs before every
   `mcp__cairn__*` call. Reads pass. Agents may create issues only in Commons with label By
   AI; update, label, link and comment on issues they created (`.agents/cairn-owned-issues.txt`,
   kept by `record_issue`, which starts empty: the Linear-era `owned-issues.txt` is not read,
   since Cairn numbers its keys separately and those keys name unrelated tickets); on any other
   ticket only set status In Progress, which `record_issue` notes in
   `.agents/claimed-issues.txt`, and comment on a claimed ticket. Every other write is denied: delete, archive, move, bulk update, undo/redo, comment edits and `api_call`,
   which reaches every Cairn operation. Coders get no Cairn access.
4. `bash_guard` keeps its issue-key check: keys agents neither created nor claimed stay out
   of commit messages, PR text and branch names. A claimed ticket may name its coder branch
   and PR (`chore/MIT-<n>`, "MIT-<n>: ...").
5. Cairn has no GitHub integration, so a PR moves no ticket: the orchestrator moves its own.

Consequences: Zach's tickets and the agents' tickets sit side by side, so the guard, not
project boundaries, keeps agents off his statuses and labels. The guard matches names and ids
of Commons (13), By AI (4) and In Progress (3) from this workspace; a renamed or recreated
label or status needs the constants in `tools/agent_hooks/` updated.

Update (MIT-981): `bash_guard` now sends `taskapp` commands to `cairn_guard.check_taskapp`.
Reads pass; `issue update`, `comment add`, `label add` and `relation add|remove` get the
matching MCP tool's check (an update only on agent-created issues); every other taskapp write,
any write with `--db` (the ownership checks read only the default database), and any form
the guard can't read, is denied. Claims and new issues still go
through the MCP tools, the only calls `record_issue` sees, and it now takes their keys from
Cairn's response. Relations with one of Zach's tickets are limited to `related`, and
`part_of` from an agent issue; removing one needs agent issues at both ends. A `parent_id`,
and a claim, must name a Commons ticket labelled For AI (5) or an agent's issue, asked of
Cairn through `taskapp --json`, so the hooks need `taskapp` on PATH and fail closed without it.
