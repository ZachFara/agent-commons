# Difficulty per error signature
Status: Proposed
Date: 2026-12-20
Source: Zach's note "Agent Commons Project" §10, "Difficulty".

Context: Review should start with the problems agents found hardest, and the holdout's effect
should count attempts saved on hard problems for more than on easy ones. Recoveries (MIT-945)
record attempts until a check passed; checks agents gave up on were not recorded.

Decision:
1. **Episodes.** A solved episode is a counted, non-flaky recovery, once per error signature it
   failed with. An abandoned episode is a check with at least `capture.min_failures` attempts
   that ended without a pass: at a user prompt, past `capture.window_minutes`, or still
   failing. The detector reports one per error signature per agent stream, and none for a check
   that shared a failing run with a check that passed (a test the runner never lists as
   passed). Stop re-derives the task's set every turn into `abandoned_checks` (migration 0043),
   deleting rows whose check has since passed; rows are correctable (`excluded`, decision 0030)
   and test keys' rows are excluded. Episodes without a signature are not ranked.
2. **Estimator** (`ranking/difficulty.py`, pure). The measure is distinct attempts; an
   abandoned episode is censored at its attempts. Each model's factor is its Kaplan-Meier
   restricted mean attempts over the global one (1 below 5 episodes); attempts are divided by
   it. Each signature's restricted mean over the adjusted attempts, to the largest adjusted
   attempt seen, is shrunk toward the global mean by method-of-moments empirical Bayes:
   weight `noise / (noise + between)`, with `noise` the pooled within-signature variance over
   the signature's episode count and `between` the variance of signature means less the mean
   noise, floored at 0. `commons rank` replaces `signature_difficulty` on every run (so does
   the daily rank the hooks start).
3. **Secondary measures.** The median seconds from first failure to pass is stored per
   signature. Tokens to fix are not: nothing records tokens per episode (the Stop hook's cost
   is per task). Command length is tested, not used: `commons rank` prints its partial
   correlation with time to fix given attempts (from 10 solved episodes); near zero, it adds
   nothing over attempts.
4. **Uses.** The review queue (dashboard, CLI and MCP `pending`) sorts by the entry's
   signature's difficulty, hardest first, then oldest; entries with no ranked signature come
   last. The per-path report (`commons report`, `--json`, the Paths page) adds
   `attempts_saved`: for pushes with an error signature, the mean attempts of the task's episode
   on that signature after a held-out push minus after an injected one, each weighted by its
   signature's difficulty over the mean difficulty (1 if unranked); `null` until both sides
   have one. An abandoned episode's attempts are a lower bound. A push with no recovery or
   abandoned check counts 1 attempt: both need `capture.min_failures`, so its failure was the
   only one, and dropping it would leave out the injections that worked at once.

Consequences: The model factor is marginal, so a model that met harder problems looks slower;
fit model and signature jointly once models share enough signatures. The variances treat
censored attempts as solved. The MCP `pending` tool's description still says "oldest first":
it is a versioned text surface, left for a text change of its own.
