# Per-test results on test runs, hashed outside full_trace
Status: Accepted (the ticket delegates the choice)
Date: 2026-12-19

Context: A test run was one exit code for the whole command (decision 0016), so `pytest`
passing after `pytest tests/test_a.py::test_x` failed could not be told apart from an
unrelated pass. Matching attempts to the same check starts with test ids (design note,
section 8 item 1). Test ids name the user's code (`tests/billing/test_acme_refund.py::...`),
so they can identify a company the way environment details can.

Decision:
- The hook reads per-test ids from the last 4,000 characters of a test run's output
  (`domain/test_results.py`): pytest (`-v` lines and the short summary), unittest (`-v` lines
  and `FAIL:`/`ERROR:` blocks), go test (`--- FAIL: TestX`, package `ok`/`FAIL` lines),
  libtest/cargo (`test x::y ... ok`), jest (`PASS`/`FAIL path`, `✓`/`✕` lines, `● a › b`) and
  vitest (marks and `FAIL  file > suite > name`). Colors are stripped. An output with only
  counts gives no ids; nothing is guessed. A failed Bash call's output is its `error` text.
- `tests_truncated` is true when the output was cut and a form the ids came from has no header
  left in the tail (pytest's `test session starts` or `short test summary info`, libtest's
  `running N tests`, vitest's `RUN v`); go, jest and unittest print none, so any cut output of
  theirs is truncated. A missing id is then no evidence that the test didn't run.
- The `test_run` event carries `failed_tests` (failed or error), `passed_tests` and
  `tests_truncated`. Skipped tests are dropped.
- Privacy: in `full_trace` the ids are kept readable, redacted. In every other mode each id is
  stored as `sha256:<hex>` (`privacy/test_ids.py`), which still says whether the same test
  failed and later passed. The hosted client hashes before sending, by the session's bound
  mode, and the server hashes again by the task's mode; hashing an already hashed id is a no-op.
  The ids travel as `test_results` beside `test_run`, whose keys older servers check exactly.
- `fixed_test_ids(runs)` (`service/hooks.py`) returns the ids some run named failed and a
  later run named passed. Stop returns them (`StopResult.fixed_test_ids`, the hosted
  `fixed_test_ids` field). `fixed_failing_tests` is unchanged: the turn nudge and the eval use it.
- No migration: `task_events.data` is jsonb. Migration 0024 was reserved for this ticket and
  is left unused.

Consequences: a recovery can now be credited to the test that failed, when the passing run
lists it (pytest needs `-v` or `-rA`; a plain `-q` pass lists no ids). jest's `✓` lines give
the leaf title only, while `●` gives `describe › title`, so a jest failure seen only as `●`
never matches a later pass. Ids depend on the runner's working directory, so the same test
run from another directory gets another id. The hash is unsalted, so it hides a name only from
someone who can't guess it; it is enough to keep names out of the store, not to keep a
guessed name from being confirmed. A per-reporter salt would stop that, at the cost of
comparing ids across reporters.
