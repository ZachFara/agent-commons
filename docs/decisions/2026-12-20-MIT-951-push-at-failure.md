# Push at failure: the error signature is the cue
Status: Proposed
Date: 2026-12-20

Context: The design (Agent Commons Project note, §14 "Paths where Commons pushes") names a
failed command, and tests failing though the command succeeded, as the best cue to push the top
one or two fixes. The injection framework (decision `2026-12-19-MIT-950-injection-framework`)
and error signatures (MIT-943) exist; this wires the two hooks to them.

Decision:
1. Cue. `hook_client.failure_cue` fires on PostToolUseFailure for Bash (path `failure`) unless
   the call was interrupted, and on PostToolUse when a test command's runner summary shows
   failures behind exit 0 (`observed_exit_code`; path `test_output`). It needs an error
   signature in the output, else nothing is pushed. The text to match is the signature's error
   type, template (placeholders removed) and library; the signature's hash goes with it.
2. Candidates. Entries have no signature column yet (the entry-fields work adds one), so the
   exact match is computed from each text candidate's symptom with the same function: hits
   whose symptom has the failure's signature go first, scored as full matches (relevance 1).
   Once entries keep an indexed signature, the lookup should read it instead.
3. Versions. The repo's lockfiles (`uv.lock`, `poetry.lock`, `requirements*.txt`,
   `package-lock.json`, `pnpm-lock.yaml`, `Cargo.lock`, `go.sum`, root only) are parsed on the
   session's first failure by pure helpers in `domain/lockfiles.py` and cached in the state
   dir. Only the libraries the output names are sent as `environment.libraries`, never the
   lockfile. Every push path now skips a hit whose `version_factor` is below 1 (another major
   version of a library the caller has), where `search` only demotes it.
4. Once per signature. Push rows record the signature's hash (`retrievals.error_signature_hash`,
   migration 0031; the hash already leaves the machine beside failed test runs in every mode).
   A task that has a push row for the signature gets nothing more for it, so a repeated failure
   never pushes the next-best entry.
5. Latency. A hosted `inject` call has 1.5 s (`INJECT_TIMEOUT`), not the 10 s of other hook
   calls; past it the push is skipped and counted per path in
   `<state dir>/injection-timeouts.json`. Local stores are not timed.

Consequences: a fix is only pushed when the failing output yields a signature. Two entries for
the same error are both pushed the first time (up to the per-injection cap) and never again in
the session. The timeout counts stay on the machine; nothing reports them yet.
