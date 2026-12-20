# Layered attribution: one verdict per attribution model
Status: Accepted
Date: 2026-12-19

Context: Several attribution models should judge the same retrieval (the event rule, the diff
check, the holdout, counterfactual replay, verifiable and plain self-reports, an LLM judge,
survival), so their verdicts can be compared and only the trusted ones feed scores and
credits. Until now `outcomes` held one row per retrieval: `used` from diff matching (decision
0036), the outcome, its evidence and the agent's assessment, and ranking read it directly.

Two shapes were possible:
- Widen `outcomes` to one row per model. One table, but its `UNIQUE (retrieval_id)` goes, and
  every reader (status, insights, contributors, trust, purges, the dashboard, corrections,
  cost recording) would have to pick one row per retrieval or double count.
- A child table `attribution_verdicts`, keeping `outcomes` as the credited summary. One more
  table and a sync step, but every existing query, correction and view stays as it is.

Decision: the child table (migration 0036).
- `attribution_verdicts (retrieval_id, attribution_model, model_version, result, confidence,
  anchors_touched, diff_match, check_passed, attempts_after, tokens_after, survived_days,
  used_for_credit, evidence)`, one row per retrieval, model and model version. Enums
  `attribution_model` and `verdict_result` (helpful, harmful, ignored, unknown) are mirrored in
  `domain/outcomes.py`.
- Two models come from the outcome row itself, model version `outcomes-v1`, written by a
  trigger on every write to `outcomes` (hooks, reports, corrections and their undo) and
  backfilled for existing rows by the same function:
  - `diff_check`, credited: `diff_match` is `used` (yes 1, partial 0.5, no 0, unknown null),
    `check_passed` is whether the outcome is a success (null for unknown or abandoned), and
    `result` is helpful or harmful when the fix was used and the check decided, ignored when
    it wasn't used, unknown otherwise. `evidence.outcome_source` says who set the outcome.
  - `self_report`, never credited: the agent's claimed outcome (`evidence.agent_outcome`),
    written only when the agent reported.
  Both copy the outcome's `created_at`, which ranking's age decay reads.
- Ranking reads `counted_attribution_verdicts` where `used_for_credit` and the result is
  helpful or harmful; the weight is `diff_match` times source times age, as before. The used
  rate reads the credited diff checks. A test builds a store at migration 0035, ranks it with
  the old queries, migrates, and checks score, used rate and success rate are unchanged; it
  repeats the check after corrections and undo.
- Exclusion follows the retrieval and its outcome: the counted view drops a verdict whose
  retrieval or outcome is excluded. Verdicts have no `excluded` of their own, and corrections
  still target outcomes, whose new values the trigger copies into the verdicts.

Consequences:
- The diff check's `check_passed` is the outcome row's, whoever set it. When no hook observed
  a test run, that is the agent's own outcome, and ranking still credits it, discounted by
  reporter reliability as before. Taking self-reported outcomes out of credit changes scores;
  that belongs to the ticket that makes the event rule the credited model.
- Today exactly one credited verdict exists per retrieval. A model that becomes credited must
  decide how it combines with the diff check (for example the diff check stops being
  credited), or ranking counts the retrieval twice.
- Models other than the two mirrored ones write their own rows; nothing keeps those in sync
  with later corrections of `used` or `outcome`.
- `reliability_pairs` still reads `outcomes` (agent claim against hook outcome); it is reporter
  weighting, not credit.
