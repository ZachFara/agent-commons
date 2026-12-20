# Learned matcher for command pairs exact keys miss
Status: Accepted
Date: 2026-12-20

Context: The recovery detector (MIT-945) matches a failing check to its pass by test id,
command key and error signature. An agent that rewrites a command between attempts
(`pytest tests/x.py`, then `pytest tests/x.py -x --lf`) gets a new key, so its retries split
into two episodes and the recovery is lost. The design note (section 8, item 5) asks for a
small learned classifier for pairs the exact rules can't decide.

Decision:
- `domain/matcher.py` holds a logistic regression on ten features of a pair (an earlier failed
  run, a later run): both ran tests, same program, same subcommand, token Jaccard of the
  command keys, one's arguments (words that aren't options) all among the other's, a shared
  target (a path, a test node or a test id), the same error signature, token Jaccard of the
  Bash tool's descriptions, a file changed between them, and the gap (capped at 60 minutes).
  All come from the stored events in microseconds. Two features beyond the ticket's list,
  both ran tests and arguments contained, were added after the first fit could not tell
  reruns from inspections. Same subagent is not a feature: the detector already tracks each
  subagent apart, so every pair it asks about has the same agent.
- The detector asks it only about a command whose key no failing check has, against each
  failing command check's latest failure. It takes the best-scoring match at or above
  `THRESHOLD`; later runs of that key join the episode without asking again. A recovery decided
  by an episode any run joined this way (failing or passing) is `matched_by = 'classifier'`
  (least reliable, after `error_signature`) and records `matcher_version` (migration 0053;
  null on other rows).
- Descriptions: the hook sends each description's distinct words as 12 hex characters of an
  HMAC-SHA256 under a random key kept per session in the state directory
  (`sessions/<hash>.salt`, pruned with the spools). The store can measure overlap within a
  session without being able to look words up, and one word hashes differently in two
  sessions. These hashes go in every privacy mode; the hosted API checks their shape (at most
  32, 12 hex characters each).
- Labels: `tools/matcher_pairs.py extract` reads local Claude Code transcripts and writes
  candidate pairs, with their command text, to `.scratch/`. A candidate is what the detector
  would ask about: a failed check and a later check in the same transcript and prompt segment,
  within 60 minutes, keys differing, the earlier key's failure still open. 4,687 candidates
  came from the transcripts on this machine; 500 were drawn in three strata (similar
  same-program pairs 300 of 317, other same-program pairs 125 of 525, different programs 75 of
  3,845), each pair weighted by its stratum's size over its sample. Commons session spools hold
  the same sessions without output, so they were not read.
- Per Zach (2026-12-19), an agent labelled the pairs under the versioned rubric
  `tools/matcher/rubric.md` (version 1): "same check" means the later command passing shows
  that what failed in the earlier one now works; anything unsure is false. The labels are
  **agent-made** (`labeler` on each row) and should be spot-checked. Only derived features,
  labels, weights and the split are committed (`tools/matcher/pairs.jsonl`), never command
  text. 54 of the 500 are the same check: 48 in the similar stratum, 6 among other
  same-program pairs, none across programs.
- Why 500 and not the ticket's 100 to 200: a first pass labelled 200 (23 same check, 4 of them
  held out). No threshold reached 0.9 held-out precision there, and 4 held-out true matches
  are too few to show it anyway. The rest of the similar stratum, where nearly every true
  match is, was labelled next, with more of the other two strata to keep their weights honest.
  The 200 kept their labels.
- Fit: ridge-penalised (λ = 1) logistic regression by Newton's method in plain Python, no
  numpy or sklearn, on the training split (366 pairs, 40 same). The split is by transcript:
  one in four held out (134 pairs, 14 same). The fit is unweighted, since the weights would
  shrink the few true matches to nothing; the threshold is chosen with the weights, as the
  lowest at which the held-out precision is at least 0.9 with at least 5 held-out true
  matches. `test_matcher.py` refits the committed pairs and checks the constants.

Result (matcher version 1, `THRESHOLD = 0.2974`), held out, weighted to the real mix:

| Threshold | Held-out precision | Held-out recall | True matches kept |
|---|---|---|---|
| 0.4191 | 1.00 | 0.10 | 2 of 14 |
| 0.3463 | 1.00 | 0.20 | 4 of 14 |
| **0.2974** | **1.00** | **0.25** | **5 of 14** |
| 0.2392 | 0.86 | 0.30 | 6 of 14 |
| 0.0947 | 0.25 | 0.35 | 7 of 14 |

At the chosen threshold the matcher kept 5 held-out pairs and all 5 are true matches; it
finds a quarter of the true matches. Five of five is thin evidence: its exact one-sided 95% lower bound on precision is about
0.55, so the 0.9 bar is met on this split but not proven. The next threshold down already
lets in a false match. The highest-scoring false pairs (all in training, up to 0.59) are
compound commands sharing a long preamble but doing different work (a `pkill ...; cd ...`
prefix, two different `python3 - <<EOF` edit scripts on one file); inspections come next
(`git log --oneline -1 origin/x` then `git log --oneline origin/x -3` scores 0.27).
A narrowed test run (`pytest x.py` then
`pytest x.py::test_y`) scores about 0.07, because a test node doesn't count as the same
target as its file; that is most of the recall left on the table.

A "linear probe" in the strict sense, a classifier on the model's internal activations, isn't
possible: API models don't expose their activations. This logistic regression on observable
features of the two commands is the practical equivalent.

Consequences: the detector now stores `matched_by = 'classifier'` recoveries; they are the
least reliable kind and carry `matcher_version`, so they can be counted apart or dropped
after a refit. A refit is two constants and a `MATCHER_VERSION` bump. The rubric's version
must be bumped if a rule changes, and pairs labelled under different versions shouldn't be
mixed without relabelling. Commands that only inspect (`git log`, `sqlite3` queries,
`python -c` probes) and edit scripts are counted as checks by the detector whenever they
fail; they make up the matcher's near misses, and excluding them from checks would help
both. Reading a
test node's file as a shared target would raise recall. The keys MIT-983 may hash in entry
mode would leave key overlap and arguments contained nothing to compare beyond the program
and subcommand; a refit would be needed then.
