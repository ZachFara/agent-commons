# Labelling rubric: are two attempts the same check?

Version: 1

Used by `tools/matcher_pairs.py` (MIT-946). Each pair is a command that failed and a later
command in the same session, with no user prompt between and different command keys. The
labeller sees both commands, the agent's description of each, whether the later one failed,
and the minutes between them. Bump the version when a rule changes; every saved pair records
the version it was labelled under and who labelled it.

**Same check** means: if the later command passes, it shows that what failed in the earlier
command now works. Label `same: true` only then.

Same check (true):

1. The same program on the same target, written differently: other output, verbosity,
   colour, fail-fast or rerun-failed flags (`-x`, `--lf`, `-q`, `--tb=short`), another working
   directory or wrapper (`cd`, `timeout`, env variables, `uv run`), a pipe into `tail` or
   `grep`, or the target spelled another way.
2. The same program, with the later target covering the earlier failing one: the whole file
   or suite after one test failed, or the same make or npm target with extra arguments.
3. The same program narrowed to part of the earlier target (one test file or test node out of
   the earlier run), when that part is what the agent is fixing: its description, or the
   earlier command's, says so, or the earlier run was a broad run of the same suite.
4. A different program that runs the same check, when the description says so: `make test`
   and `uv run pytest`, `npm test` and `npx jest` on the same files.

Not the same check (false):

1. A different job: build against test, lint or type check against test, install against
   run, a formatter against a linter, a migration against a test.
2. Inspecting rather than checking: printing a version, listing, reading logs, `curl` for a
   status, `git status` or `git log`, querying a database, a one-off `python -c` probe, even
   with the same program as the check.
3. The same program on unrelated targets: another test file that doesn't contain the failing
   one, another script, another make target, another URL or another subcommand
   (`git commit` against `git push`, `gh pr view` against `gh pr checks`).
4. Steps of one workflow: commit then push, create then merge, start a server then call it.
5. Anything unsure. Precision comes first: a false match records a recovery that never
   happened, while a miss only loses one.

The later command's own result doesn't change the label: label what it checks, not how it
ended.
