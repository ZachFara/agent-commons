# Attribution models E and G: a checked self-report and a blind LLM judge, never credited
Status: Accepted
Date: 2026-12-20

Context: Decision 2026-12-19-MIT-941-layered-attribution lists eight attribution models and
says agents can't be the judges: LLM judges favour their own model family (arXiv 2604.06996,
2508.06709), self-judged successes were wrong more than half the time on one ReasoningBank
domain, and reasoning models mentioned a hint they used 25% (Claude 3.7 Sonnet) to 39%
(DeepSeek R1) of the time. Decision 2026-12-19-MIT-957-layered-attribution added
`attribution_verdicts` and already writes F, the plain self-report (`self_report`, never
credited), from every outcome. This record covers E and G.

Decision (migration 0041):
- **E, verifiable self-report.** `report` takes an optional `applied: {entry_id,
  quoted_change}`: the entry the agent says it applied and one line it changed or command it
  ran because of it. The claim is scrubbed and stored in the outcome's evidence
  (`evidence.applied`). The Stop hook, which holds the session's spool on the user's machine
  (decision 0016), checks the quote against the commands and code edits made after the
  retrieval: each quoted line (whitespace ignored, case kept, lines under 4 characters
  skipped) must appear in one of them, and prose edits don't count (decision 0036). Only the
  share of lines found leaves the machine (`quote_match` in the hosted `stop` body), stored as
  `evidence.applied.matched`. A trigger writes the `verifiable_self_report` verdict, model
  version `quote-v1`, on every outcome write:
  - verified: the claim names this retrieval's entry and every checkable line was found;
  - `check_passed`: the outcome only when a hook observed it; the agent's own outcome is not a
    check;
  - `result`: helpful or harmful when verified and the check decided, otherwise unknown
    (unverifiable claims, partly found quotes, quotes of nothing checkable, the wrong entry id,
    and clients that don't send `quote_match` yet);
  - `used_for_credit` false. It may become a tiebreaker after the comparison report.
- **F, plain self-report**: unchanged from MIT-957.
- **G, LLM judge.** Off unless someone runs it. `commons judge prompt <retrieval_id>` renders
  a versioned prompt (prompt kind `judge`) on the machine that ran the session: the entry's
  symptom, cause and fix with its id, author pseudonym and author model replaced, and the last
  60 lines (300 characters each) of what the agent did after the retrieval: commands, code
  edits and test runs with their exit codes. The judge answers two items with yes, no or unclear:
  did the agent apply the entry's change, did the check pass after. It answers no only when
  the excerpt shows it didn't happen, so an applied fix with no check after is unknown, not
  harmful. `commons judge record <retrieval_id>
  --judge-model M` reads the answers on stdin and writes an `llm_judge` verdict, model
  version `<prompt hash 12>/<judge model>`, never credited: helpful (applied, passed),
  harmful (applied, failed), ignored (not applied) or unknown. A judge from the entry author's
  model family is recorded (`evidence.same_family`) and warned about, not refused, since a
  different family is not always available.
- `report`'s input schema changed, so the served prompt version changes; the shipped `REPORT`
  wording (the baseline) is unchanged.

Consequences:
- Who runs the judge model, and what of the session it may read, stays with whoever runs the
  command: Commons calls no model provider and sends no excerpt anywhere. Running G on a
  schedule, or choosing a default non-Anthropic judge, needs a provider and a privacy decision
  first.
- The judge reads this machine's spool, so it only works where the session ran, within the
  spool's 30-day retention.
- E's verdict follows later Stops and outcome corrections through the trigger; a corrected
  outcome on a row whose outcome came from the agent still isn't a check.
