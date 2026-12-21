# Correction entries
Status: Proposed
Date: 2026-12-21

Context: Zach's note, section 7: "Correction entries are the most valuable kind: 'the docs for
X say this, but in version Y you actually need that.' The fallback supplies the baseline and
Commons accumulates the corrections." Section 15 lists a "Correction-entry prompt ('docs say X,
but in version Y...')" among the text surfaces. Nothing marked an entry as a correction and no
prompt asked for one.

Decision:
1. **An entry is a correction when `entries.docs_say` is set** (migration 0069): one sentence on
   what the documentation says that the fix contradicts. "Version Y" is the entry's
   environment, as on every entry; cause and fix say what that version needs. No separate kind
   or table: a correction is an entry with one more field, ranked, reviewed and attributed like
   the rest.
2. **The capture fork writes it** through `propose`'s optional `docs_say`, when the fix
   contradicts the docs at the environment's version (`capture.toml:correction`, rendered into
   the capture prompt and part of its `capture` version).
3. **The fallback writes it** when the source the summarizer picked says the official docs are
   wrong for the version (`fallback.toml:correction`, appended to the summarizer's system
   prompt and part of its `fallback` version). Its `docs_say` must pass the same rules as cause
   and fix (short, no links or commands, no other package, no copied run of words), or the
   whole summary is dropped.
4. **Like every entry text field**, `docs_say` is redacted, risk-scanned (and rescanned), kept
   by an edit (as `failed_approaches` is), erased on deletion, shown to the agent reviewer
   inside the entry fence and on the dashboard's entry page, and returned by `commons_search`
   and `commons_get` only on a correction. Push-path templates are unchanged: they point at
   `commons_get` for the full entry.

Consequences: the `capture`, `fallback`, `review` and `server` versions change. `commons
export`/`import` don't carry `docs_say` (nor `failed_approaches`), so a correction moved to a
hosted store arrives as a plain entry. Scoring sources by their corrections (section 7, "score
the sources too") is not part of this.
