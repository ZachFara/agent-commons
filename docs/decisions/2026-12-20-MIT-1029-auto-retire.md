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
1. `commons rank` (also run when ranking is stale) acts on every live approved entry whose
   credited verdicts (`credited_verdicts`, the layered setup of MIT-1024) from the last 90
   days, since the latest human review or reopen, are more than `COMMONS_RETIRE_HARMFUL_RATE`
   harmful (default 0.5; 0 up to, not including, 1), in either of two sets:
   - all of them, versions pooled;
   - from a version change on: the library version where the helpful rate fell, within one
     using model's verdicts, else the model version where it fell. This is the stale decay
     rule (`version_drop`, `model_drop`, MIN_SAMPLES 3 a side, a fall of 0.3) run over the
     same windowed credited verdicts.
   Either set needs at least 5 verdicts and harm from at least 2 distinct reporters; the
   version rule also needs 2 distinct reporters before the cut.
2. Only verdicts that can't be cheaply faked count (security review on the ticket): never the
   author's own retrievals, and only replay verdicts (the server's own) or verdicts from
   reporters at trust level 1 or above. A new pseudonym is free, so many TL0 reporters can't
   retire an entry. Reporter reliability is not an alternative: it measures how often a
   reporter's self-reports agree with its own hook reports, both sent by the same client, so a
   fake reporter scores 1.0 for nothing. Survival (H) counts only through a trusted reporter.
3. Strict rules are the default. They relax only when the store itself has one reporter row,
   the note's first phase, a personal memory: there the author's own verdicts count, no trust
   level is needed, and one reporter is enough on each side. Which process runs rank doesn't
   matter, because admin commands (`commons rank`, corrections, purges) run against the
   shared store from a plain CLI.
4. What happens: an entry no human approved is retired, a `retire` review with source `auto`
   and its reason, which wins over the decisions before it (`review_state`); a human restore
   after it wins again. An entry a human approved, and any entry the version rule finds
   (askers declare their own versions, so the subset is theirs to pick), is never retired
   outright: it is reopened (pending, out of retrieval) with an automatic review whose reason
   starts `auto-retired: `, back in the queue for a human to decide.
5. It also acts on every live approved entry older than 180 days with no credited helpful
   verdict in the last 180 days (in a shared store, not from the author's own retrievals) and
   no human review or reopen in them: "hasn't helped in a long time" (§9). 180 is three times
   the 60-day dormant flag, which stays advice. Item 4 decides retire or reopen.
6. The human is told: `commons rank` prints each one, and the dashboard's Queue page lists
   every entry still retired or flagged this way, with the reason. Restoring or approving it
   undoes it and starts the count over, for these rules and for the reopen rule.
7. It runs before the reopen rules, so strong evidence acts first and weaker evidence (3
   failures) still reopens.

Consequences: Harmful and long-unhelpful entries leave search without waiting for a human.
Open for Zach: whether 180 days is the right "long time", and whether an entry never retrieved
in that time should be retired too (it is now: nothing credited it as helpful). Revisit the
thresholds once real credited verdicts build up.
