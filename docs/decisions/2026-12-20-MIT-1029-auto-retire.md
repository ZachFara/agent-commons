# Retire an entry automatically when its credited harmful rate rises
Status: Accepted
Date: 2026-12-20
Source: Zach's note "Agent Commons Project" §9, "Retire a contribution when its harmful rate
rises after a version change", and §16, "nothing that affects credits, rankings or retirement
rests on what an agent says". The note wins over decision 0026 and MIT-965.

Context: Decay and absorption only flagged entries for a human (MIT-965); nothing retired an
entry on its own. Human-approved entries that kept failing went back to the queue (0026,
amended), and provisional ones that mostly failed too (0028), both on raw hook outcomes.

Decision:
1. `commons rank` (also run when ranking is stale) retires every live approved entry whose
   credited verdicts (`credited_verdicts`, the layered setup of MIT-1024) are more than
   `COMMONS_RETIRE_HARMFUL_RATE` harmful (default 0.5; 0 up to, not including, 1). It counts
   helpful and harmful verdicts (hosted: from reporters other than the author) since the
   latest human review or reopen, in either of two sets:
   - the last 90 days, all versions pooled;
   - from a version change on: the library version where the helpful rate fell, within one
     using model's verdicts, else the model version where it fell. This is the stale decay
     rule (`version_drop`, `model_drop`, MIN_SAMPLES 3 a side, a fall of 0.3) run over
     credited verdicts instead of hook outcomes, so an entry that helped lib v1 users and
     harms lib v2 users is retired even when its pooled rate stays at or below half.
   Either set needs at least 5 verdicts and, in a hosted store, harm from at least 2
   reporters, so one reporter can't retire an entry. A local store (not `is_hosted()`) is the
   note's first phase, a personal memory: one reporter acts for the whole machine and writes
   every entry, so there the author's own credited verdicts count and one reporter's harm is
   enough. These verdicts are programmatic (hook-observed, layered), never what an agent said.
   `commons rank` run from the CLI against a hosted database counts as local; the hosted
   server ranks itself (`ranking_is_stale` on session start) in hosted mode.
2. It also retires every live approved entry older than 180 days with no credited helpful
   verdict in the last 180 days and no human review or reopen in them: "hasn't helped in a
   long time" (§9). 180 is three times the 60-day dormant flag, which stays advice.
3. Each retirement is a `retire` review with source `auto` and its reason. An automatic retire
   wins over the human decisions before it (`review_state`); a human restore after it wins
   again.
4. The human is told: `commons rank` prints each one, and the dashboard's Queue page lists
   every entry still retired this way, with the reason. Restoring it from the entry page undoes
   it and starts the count over, for these rules and for the reopen rule.
5. It runs before the reopen rules, so strong evidence retires and weaker evidence (3
   failures) still reopens.

Consequences: Harmful and long-unhelpful entries leave search without waiting for a human.
Open for Zach: whether 180 days is the right "long time", and whether an entry never retrieved
in that time should be retired too (it is now: nothing credited it as helpful). Revisit the
thresholds once real credited verdicts build up.
