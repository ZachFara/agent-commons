# Who counts toward the minimum-contributors rule, and which languages are shared
Status: Proposed
Date: 2026-12-20

Context: The k rule of decision 2026-12-19-MIT-970 counted every entry's reporter with the same
environment, including pending, rejected, superseded and deleted entries and fresh or test
keys. A few throwaway keys with junk proposals could reach k and publish a combination only one
company has. A security review also found that any `language` that parsed as a name and version
was kept, so an internal DSL's name reached the shared store and the coarse view.

Decision:
1. **Only live, reviewed entries count**: `status = 'approved'`, not superseded, not deleted.
   Pending, rejected and retired entries don't.
2. **Only trusted reporters count**: not suspended, holding at least one key that isn't a test
   key (decision 0030), and created at least 30 days ago (`MIN_REPORTER_AGE` in
   `service/environments.py`). Age is the smallest track-record rule the existing reporter data
   supports: every reporter has `created_at`, while trust levels (0028) need 5 approved entries
   and no reporter has reached TL1 yet, so a TL1 rule would show every environment coarse.
   Combined with rule 1, a reporter must wait a month and get an entry approved by a human
   (fresh reporters are TL0, so nothing of theirs is auto-approved).
3. **Language allowlist**: `language` is kept, and shown in the coarse view, only when its
   family is in `PUBLIC_LANGUAGES` (`privacy/environment.py`, next to `COMMON_TOOLS`). A
   language's name keeps the strict grammar (letters, digits, `+`, `#`, plus `.js`); a version
   glued to the name must match the whole token. Tools keep the wider grammar and their own
   gate (`COMMON_TOOLS` or the public package list).

Consequences: junk from fresh or test keys can't make a rare environment visible, at the cost
of a month's delay before a new contributor's entries count toward k. Entries a reporter wrote
with a test key still count if that reporter also holds a real key and a reviewer approved them:
entries don't record which key wrote them, and decision 0030 expects reviewers to reject
test-key proposals. A language outside the allowlist is dropped; if it was the only versioned
key, the hosted propose is rejected, as for internal libraries. Revisit the age once trust
levels have data: TL1 is the stronger signal.
