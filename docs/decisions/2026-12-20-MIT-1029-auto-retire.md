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
   helpful and harmful verdicts from the last 90 days, from reporters other than the author,
   since the latest human review or reopen. It needs at least 5 of them, and harm from at
   least 2 reporters, so one reporter can't retire an entry.
2. Each retirement is a `retire` review with source `auto` and the numbers as its reason. An
   automatic retire wins over the human decisions before it (`review_state`); a human restore
   after it wins again.
3. The human is told: `commons rank` prints each one, and the dashboard's Queue page lists
   every entry still retired this way. Restoring it from the entry page undoes it and starts
   the count over, for this rule and for the reopen rule.
4. It runs before the reopen rules, so strong evidence retires and weaker evidence (3
   failures) still reopens.

Consequences: Harmful entries leave search without waiting for a human. The rule does not yet
name the version where the harm began; the stale decay flag still does that, as advice.
Revisit the thresholds once real credited verdicts build up.
