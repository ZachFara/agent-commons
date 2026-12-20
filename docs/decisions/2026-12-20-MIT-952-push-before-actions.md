# Push before actions: installs, builds and edits to anchored files
Status: Proposed
Date: 2026-12-20

Context: Decision `2026-12-19-MIT-941-push-querying-paths` lists PreToolUse on installs, builds
and edits among the push paths (Agent Commons Project note, section 14: "known gotchas for that
package and version", "matching entries only"). `2026-12-19-MIT-950-injection-framework` builds
what every push shares, and MIT-949 stores each entry's anchors (files, packages, commands,
flags), derived from its fix.

Decision:
1. A PreToolUse hook (`commons hook pre-tool-use`, matcher `^(Bash|Edit|Write|MultiEdit)$`,
   installed by `install-hooks` and the plugin; `doctor` warns when it is missing). It only
   ever returns `additionalContext`: never a permission decision, so Commons never blocks or
   denies a tool call.
2. Bash: `domain/commands.py` `planned_install` finds the last install (the `INSTALL` regex in
   `domain/observations.py`, now also `poetry add` and `cargo add`) or build (`npm run build`,
   `cargo build`, `go build`, `uv sync`, `npm ci`, `docker build`, `make`, lockfile installs)
   the command runs, past `cd`, wrappers, runners and options between the program and its verb
   (`pnpm --filter web add`, `yarn workspace web add`). It names the packages with the
   requested version (`x==1.2`, `x@1.2`, `name=1.2`), skipping options and their values
   (`-w packages/app`, `-r requirements.txt`), paths and URLs. Any other command sends nothing.
   The cue is the install's command key (path `install`); the store matches entries anchored to
   that key, or to a package it installs, or naming one in `environment.libraries`.
3. Edit, Write, MultiEdit: the cue is the file's path relative to the project
   (`CLAUDE_PROJECT_DIR`, else `cwd`), or only its name outside it, so no home path leaves the
   machine (path `edit`). It matches file anchors equal to any trailing part of the path:
   `alembic.ini` and `server/alembic.ini` both match an edit of `server/alembic.ini`.
4. Both cues carry the repo's declared dependencies (pyproject.toml, package.json) as the
   environment, and the requested version overrides the declared one, for the version factor.
   Hits are approved entries scored like the SessionStart index (relevance 1, version factor,
   outcome score). The default `min_score` is 0.4 for both, above the failure path's 0.3:
   nothing has gone wrong yet. Once per entry per session and the session budget apply as for
   every push.

Consequences: anchors hold literal repo-relative paths (the anchor parser never writes a glob),
so trailing-part equality is the whole of the matching; an anchor glob such as `vite.config.*`
would need matching in Python or a LIKE pattern. A compound command cues only its last install
or build. Package names are lowercased, not PEP 503-normalized (`typing_extensions` and
`typing-extensions` differ). An anchor's version range is not compared with the requested
version; only `environment.libraries` versions feed the version factor. Each edit costs one
store round trip (and one unit of a hosted key's search rate limit).
