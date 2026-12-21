# Layered credit: no credit on an agent's word, H and D credited, the holdout never off
Status: Accepted
Date: 2026-12-20
Source: Zach's note "Agent Commons Project" §16, "First version: the layered setup", which wins
over earlier records (MIT-957, MIT-958, MIT-960).

Context: An outcome the agent reported (`report`, `outcome_source` agent) became the outcome
when no hook saw a test, and the credited diff check took helped or harmful from it, so ranking
rested on the agent's word, discounted by reporter reliability. Ranking read only the diff
check; survival (H) and replay (D) were recorded but never credited. `holdout_rate` 0 turned the
holdout off. The note: "nothing that affects credits, rankings or retirement rests on what an
agent says"; "A plus B on every retrieval"; "C always running ... never switched off"; "H added
when available ... upgrades or downgrades a credit"; "D on a sample".

Decision (migration 0063):
1. The diff check decides only on a hook-observed outcome. Otherwise `check_passed` is null and
   its result unknown. The agent's claim stays in its never-credited `self_report` verdict and
   in reliability pairs (reporter weighting). Existing rows are rewritten. Retirement (decay's
   used outcomes) reads only hook-observed outcomes.
2. `survival` and `replay` verdicts are written with `used_for_credit` true; existing rows are
   updated. Held-out retrievals still credit nothing (0037's trigger).
3. `credited_verdicts`, one row per retrieval, in layers:
   - A plus B as in 0038: the decided event rule unless the diff check found none of the fix,
     else the diff check.
   - D settles: a decided replay verdict (helpful, harmful or ignored) replaces A plus B.
     Replay runs on its sample: disputed, high-impact and possibly poisoned retrievals.
   - H turns a credit: when the result so far is helpful or harmful, a decided survival
     verdict replaces it (landed: helpful; reverted: harmful). It never credits a retrieval
     the layers below left ignored or unknown. The hook client posts it, so (security review)
     it never overrides a decided replay, which the server runs; it never counts on a
     retrieval by the entry's own author; and a stored survival verdict is write-once.
4. Ranking scores each retrieval's credited verdict where it is helpful or harmful, weighted by
   the diff check's diff_match (1 when B found none or didn't judge: the deciding layer saw
   the entry matter) and age. No source or reliability weight is left: nothing credited rests
   on a self-report.
5. `injection.holdout_rate` is 0.10 to 0.20. 0 turns it off only when `COMMONS_EVAL_HOLDOUT_OFF`
   is `1`, which the eval runner and the test helpers set. Elsewhere a 0 (INSTALL.md once
   offered it) runs at the default 0.15 and `commons status` warns, so an old install keeps its
   pushes. A hosted server parses a client's 0 and raises it to its own rate (`stricter`).

Consequences:
- Entries whose only evidence was agent-reported outcomes fall back to the 0.5 prior.
- A survival verdict arrives about 14 days later, so a credit can change then.
- `user_accepted` and `user_rejected` come only from agent reports, so they never credit.
- An admin correction of an agent-reported outcome still credits nothing (its source stays
  agent); correcting a hook-observed one does.
- The track-record figures shown with hits ("helped N of M times", `OUTCOME_STATS`) and a
  contributor's "worked" counts still count agent-reported outcomes; they are display, not
  credit, ranking or retirement.
