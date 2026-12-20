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

## Comparing the models (MIT-963)

`commons report attribution` and the dashboard's Attribution page (`/attribution`, admin) set
every model but the two references (A, B, E, F, G, H) against:
- **replay (D), per retrieval:** the model's decided verdict (helpful, harmful or ignored)
  against the latest decided replay verdict on the same retrieval;
- **the holdout (C), per entry:** the model's direction on the entry (helpful or harmful,
  whichever its verdicts on the entry's shown retrievals said more; ties are left out) against
  the holdout's effect direction (shown minus held out, only where the 95% interval leaves out
  zero, both arms at `COMMONS_HOLDOUT_MIN_N`).

Each gets a confusion matrix, Cohen's kappa and n. Undecided verdicts, held-out retrievals,
excluded rows and deleted entries are left out. Self-reports (E, F) and the LLM judge (G) also
get a row per model family of the model that gave the verdict (the agent's, or the judge's),
split by whether it is the entry author's family, to expose self-preference.

**Rule** (`domain/agreement.py`), applied to each row:
- **credit:** kappa >= 0.6 against replay on >= 50 retrievals, and kappa >= 0.6 against the
  holdout on >= 20 entries;
- **tiebreaker:** kappa >= 0.4 against replay on >= 50 retrievals, unless the holdout has
  >= 20 entries and its kappa is below 0.4;
- **keep off:** otherwise, including too few cases.

A self-report or judge gets no more than its least trusted family row with >= 50 replays. The
recommendation is advice: nothing changes `used_for_credit` automatically; Zach decides.
