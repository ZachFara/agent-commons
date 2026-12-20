# Attribution model A, the event rule
Status: Accepted
Date: 2026-12-20

Context: The layered setup (decision 2026-12-19-MIT-941-layered-attribution) credits a retrieval
by A plus B: the event rule decides helpful, harmful or ignored, and the diff check confirms the
fix was used. Decision 2026-12-19-MIT-957-layered-attribution left open how a second credited
model combines with the diff check, since every credited reader would otherwise count a
retrieval twice. File anchors are repo-relative, but the store only sees hashes of absolute
paths, so it can't tell when an anchored file was edited.

Decision:
- The rule (`domain/event_rule.py`, version `event-rule-v1`). K is every check failing at the
  retrieval under the recovery detector's identity: the failing test ids when there are any,
  else the failing command keys (error signatures never pass, so they only tell a new failure
  from the old one). Helpful: an anchor touched inside the window, then a run of K passed
  inside it. Harmful: after the touch, K's next run failed with a signature K hadn't shown, or K
  kept failing until the window closed. Ignored: no anchor touched before the window closed or
  before K passed some other way. Unknown: no anchors, no failing check, K not rerun after the
  touch, or the window still open.
- The window closes 30 minutes after the retrieval or at the 6th user prompt after it (5 more
  turns), whichever comes first. Both are defaults of `EventWindow`, not user config yet.
- The hook client finds the first anchor touch from its spool (files by path suffix, commands
  by key words, packages by install commands or manifest and lockfile edits, flags by text) and
  sends only that time (`anchors_at`). Stop judges every shown (injected, not pointer-only)
  retrieval again over the whole task, so a window open at one Stop is decided at a later one.
  A session that ends inside it stays unknown, so no nightly pass is needed. Hooks that send no
  `anchors_at` get no verdict.
- Verdicts are credited (`used_for_credit = true`). The view `credited_verdicts` (migration
  0038) gives one credited verdict per retrieval: the event rule's when it is decided and the
  diff check didn't find the fix absent (`diff_match` 0), otherwise the diff check's. The path
  report and the fallback router read it.
- Ranking still reads only the diff check, as decision 2026-12-19-MIT-941-layered-attribution
  says, until a change moves the score.

Consequences: credit for paths and fallback sources now rests on events, not on the agent's
word, wherever the event rule decided. Agreement between A and `used` shows in `commons report`
before anyone moves the score. Times compare the client's clock (anchor touches) with the
store's (runs, retrievals); hosted clock skew of a few seconds can misorder a touch and the run
right after it. Version ranges on package anchors aren't checked yet.
