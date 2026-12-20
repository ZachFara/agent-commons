# Layered programmatic attribution, models A to H
Status: Proposed
Date: 2026-12-19
Source: Zach's note "Agent Commons Project" §2 step 5, §3 (Principles), §16 (Attribution) and
§17 (Outcomes, design notes).

Context: Attribution decides whether a delivered entry helped, and it feeds ranking,
retirement, credits, reporter weighting and every experiment. Today an outcome is one row per
retrieval: `used` from the diff (decision 0036) and the outcome from hooks, with the agent's
assessment stored beside them (decisions 0016, 0017). Agents can't be the judges: LLM judges
favour their own model family's outputs (Pombal et al., arXiv 2604.06996; arXiv 2508.06709),
self-judged successes were wrong more than half the time on one ReasoningBank domain, and
reasoning models mentioned a hint they used only 25% (Claude 3.7 Sonnet) or 39% (DeepSeek R1)
of the time.

Decision:
1. Eight attribution models, each writing its own verdict on a retrieval:
   A. Event rule: credit only if the entry was injected while a check was failing, the next
      edits touched its anchors, and the same check passed within a few turns; harmful if
      followed and the check still failed; ignored entries get no credit.
   B. Diff check: overlap between the entry's fix and the actual diff (today's `used`).
   C. Randomized holdout: withhold 10 to 20% of confident matches and compare.
   D. Counterfactual replay: fork at the injection point with and without the entry (the agent
      version of ContextCite), on a sample.
   E. Verifiable self-report: "which entry id did you apply, quote the line you changed",
      checked against the diff; unverifiable claims are discarded.
   F. Plain self-report or votes.
   G. LLM judge, from a different model family, blind to the author, on yes/no rubric items.
   H. Longer-term outcome: the change landed and survived (for example 14 days) unreverted.
2. Outcomes become one row per retrieval per attribution model: `attribution_model`,
   `model_version`, `result` (helpful, harmful, ignored, unknown), `used_for_credit`,
   `anchors_touched`, `diff_match`, `survived_days`. Today's `used` is closest to model B and
   `agent_assessment` to model F; the outcomes migration decides how existing rows map.
3. First version, the layered setup: A plus B on every retrieval; C always running and never
   switched off; H added when available, upgrading or downgrading a credit later; D on a sample
   (disputed, high-impact and possibly poisoned entries); E only as a tiebreaker where it can be
   checked; F and G recorded but never credited.
4. Rule: nothing that affects credits, rankings or retirement rests on what an agent says.
   Scores are computed from outcome rows with `used_for_credit` only. A self-report or judge
   gains a role only after it has shown agreement with the programmatic models.
5. Every model's verdict is logged on the same retrievals, and a comparison report measures how
   often each agrees with the holdout and with replay.

Consequences: credits and rankings rest on events a reporter can't talk its way into, which the
pay-in economy needs (it is the likeliest target for gaming). The holdout withholds some help
from real sessions by design; it is the only fair answer to "does this entry help on average"
and also corrects for Commons changing the failures it learns from. Replay is expensive, so it
stays sampled. Ranking v0 (decision 0017) keeps working on model B rows until the event rule
and holdout have data; switching the score to the layered setup is its own change. Built in
milestone M3 (Attribution v1).
