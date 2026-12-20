# Offline replay and a per-path report
Status: Proposed
Date: 2026-12-20
Source: Zach's note "Agent Commons Project" §14, "Testing when each path fires".

Context: Every querying path can be turned on or off (decision 2026-12-19-MIT-941). Those
choices should rest on evidence: when a path would fire, what it costs in tokens, and whether
what it showed helped.

Decision:
1. **Replay.** `tools/replay_injections.py FILE ...` runs recorded sessions through
   `decide_injection` against the store `COMMONS_DATABASE_URL` names (a restored snapshot),
   each session in a rolled-back transaction, and prints per push path the would-fire count,
   entries and tokens, and the `file:line` of each moment it fired. `--config` takes an
   `injection` object, so thresholds can be tuned before a path is turned on. It reads Claude
   Code transcripts and Commons session spools. The store's task events hold hashed keys, not
   text, so they can't be replayed. Until the push path tickets ship their cue builders, the
   script derives cues itself: a prompt; an install command before it runs; an edited file's
   path; a failed command's output; a test run's output when its summary failed though the
   shell said 0. `session_index`, `stop` and `compaction` are listed as not replayed.
2. **Report.** `store.insights.path_report` gives, per value of the retrievals `path` check
   (`search`, the eight push paths, `mcp_get`, `subagent`) over 30 days of counted
   retrievals:
   - `fired`: times the path put entries forward, one task's rows from one transaction (one
     search, or one push).
   - `injected`, `held_out`: retrievals shown, and those the holdout withheld.
   - `tokens_injected`: the sum of `tokens_injected` over injected rows (`search` rows have
     none, so 0).
   - `helpful`, `harmful`, `ignored`: verdicts from credited attribution models only
     (`used_for_credit`), excluded rows left out.
   - `net_tokens`: the mean task cost (`outcomes.tokens_in + tokens_out`) after a held-out
     retrieval minus the mean after an injected one, times the injected retrievals with a
     cost. The task cost includes the injected text, so this is already net of it. It is
     `null` until the path has both held-out and injected rows with a cost, so it fills in
     once the holdout (MIT-958) runs.
   The dashboard's "Querying paths" page (`/paths`, admin) and `commons report` show it.
3. **Export for cost-lens.** `commons report --json` prints only these figures:
   `{"window_days": 30, "paths": [{"path": "failure", "fired": 3, "injected": 2,
   "held_out": 1, "tokens_injected": 100, "helpful": 2, "harmful": 1, "ignored": 0,
   "net_tokens": 16000}, ...]}`, one object per path in the order above, every count an
   integer and `net_tokens` an integer or `null`. cost-lens reads `tokens_injected` as tokens
   Commons added and `net_tokens` as tokens it saved, per path. New keys may be added; existing
   ones keep their meaning.
4. **Seeded pull-path runs.** `tools/agent_eval.py pulls` runs the known-entry scenarios
   with hooks off, several repeats, once per pull path: `mcp` (the commons server alone) and
   `skill` (the server plus the plugin's skill), as conditions `pull-mcp` and `pull-skill`;
   `report` compares them. The subagent condition comes with MIT-954. The one-session smoke
   run is in `docs/eval/README.md`, "Condition: one pull path at a time".

Consequences: No migration: everything comes from columns 0030 and 0036 added. Verdict counts
count verdicts, so two credited models judging the same retrieval count twice; today only
`diff_check` is credited. Thresholds still start at the MIT-950 defaults until a replay over
real sessions says otherwise.
