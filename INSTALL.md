# Installing Agent Commons

These steps are written for a coding agent (Claude Code) setting Agent Commons up for its user.
Run them in order. Ask the user before installing software or changing files outside this repo,
and stop and report if a step fails.

If the user gave you a server URL and an API key, follow "Joining a hosted server" at the end
instead of steps 2, 3, and 6. If they want to run a server for a group, see "Hosting".

## 1. Prerequisites

Check each, and offer to install what's missing (with the user's confirmation):

- Docker, with the daemon running: `docker info`
- uv: `uv --version` (install: https://docs.astral.sh/uv/getting-started/installation/)
- Python 3.11 or newer is not required up front; uv downloads it when needed.

Clone the repository somewhere permanent. The MCP server runs from this directory, so don't
use a temporary folder:

```
git clone https://github.com/ZachFara/agent-commons.git ~/agent-commons
cd ~/agent-commons
```

Below, `<path>` means the absolute path of this clone.

## 2. Database

```
cd <path>/db && docker compose up -d --wait
cd <path> && uv run commons migrate
```

`migrate` should print `applied ...` lines the first time and `database is up to date` after.

If port 5432 is already in use, pick another port, start Postgres with it, and remember the
URL for step 3:

```
cd <path>/db && COMMONS_DB_PORT=5433 docker compose up -d --wait
export COMMONS_DATABASE_URL=postgresql://commons:commons@localhost:5433/commons
cd <path> && uv run commons migrate
```

## 3. Register the MCP server

Use user scope so the server is available in every project:

```
claude mcp add --scope user commons -- uv run --directory <path>/server commons-mcp
```

If you used a non-default port in step 2, pass the URL to the server:

```
claude mcp add --scope user commons -e COMMONS_DATABASE_URL=<url> -- uv run --directory <path>/server commons-mcp
```

## 4. Hooks

Tell the user this adds Agent Commons hooks to `~/.claude/settings.json` (their other hooks are
kept, and the previous file is saved next to it as `settings.json.agent-commons.bak`), then run:

```
cd <path> && uv run commons install-hooks
```

The hooks give each session a task id and record test results; edits and commands stay on this
machine (decision 0016). Running the command again updates the hooks in place.

Hooks can also push matching entries into the agent's context (a failed command, an install,
an edit, the end of a turn). Each of these push paths is set in the `injection` object of
`~/.config/agent-commons/config.json`; leave it out for the defaults:

```json
"injection": {
  "failure": {"enabled": true, "min_score": 0.3},
  "prompt": {"enabled": false, "min_score": 0.5},
  "session_token_budget": 1500,
  "max_entries_per_injection": 2,
  "once_per_entry_per_session": true,
  "risky": "skip",
  "holdout_rate": 0.15,
  "session_index_size": 3
}
```

The paths are `failure`, `test_output`, `install`, `edit`, `prompt`, `session_index`, `stop`
and `compaction`. By default `failure`, `test_output`, `install`, `session_index` and `stop`
are on at `min_score` 0.3, and `install` at 0.4; `edit`, `compaction` and `prompt` are off
(turn one on with `"edit": {"enabled": true}`). `install` and `edit` fire before an install or
build and before an edit to a file an entry names, when nothing has failed yet, so their
`min_score` is 0.4. Once a session has been shown
`session_token_budget` tokens of entries, nothing more is pushed. `risky` is `skip` (never push
an entry the risk scanner flagged) or `warn` (push it only as a warning). A misspelt key is an
error, not ignored. `holdout_rate` is the share of pushes withheld at random, so Commons can
tell whether its entries help (0.10 to 0.20; it is never off: outside eval and test sessions,
which set `COMMONS_EVAL_HOLDOUT_OFF=1`, a 0 runs at the default 0.15 and `commons status` says so). `commons inject <path> "<error text>"` shows what a path would push, without logging
anything or applying the holdout. On a hosted server the store has its own `injection` settings, which its operator sets
(`commons admin injection`, under Hosting; the defaults above until set). Yours are read over the
store's and can only tighten them (turn a path off, raise a `min_score`, lower the budget, raise
`holdout_rate`), never loosen them: `edit`, `compaction` or `prompt` pushes only when the store
allows that path and your config turns it on, since a path off on your machine sends nothing.
Every push counts against the key's search rate limit. `session_index_size` is how many entry titles the SessionStart index shows for the
repo's dependencies; 0 turns it off. The `prompt` path sends a prompt's text to the store only
when it is on; every prompt sends its SHA-256, never its text.

Against a hosted server the SessionStart index is off unless the `injection` object names
`session_index`, and a push sends only what the session's privacy mode allows: in `local`,
nothing; in `entry`, only library names on the public package list (fetched from the server
once a day) and a failure's error type and signature hash, never its message template; in
`full_trace`, every library and the template. A failed test run's error signature is sent the
same way, and the server keeps it so even from older hooks. In every mode a library's version is sent only
when it is a plain version spec: a dependency given as a URL, a `git+` or `file:` reference or
a path is left out, with any token in it. An edited file outside the repo is sent as its name.

The `failure` and `test_output` paths fire when a Bash command fails, or when its tests fail
behind a pipe, and push the fixes for that error once per session. They read the repo's
lockfiles (`uv.lock`, `poetry.lock`, `requirements*.txt`, `package-lock.json`,
`pnpm-lock.yaml`, `Cargo.lock`, `go.sum`) for installed versions; only the libraries the error
names are sent. Against a hosted server a push that takes over 1.5 seconds is skipped, so the
agent never waits on it; `~/.local/state/agent-commons/injection-timeouts.json` counts the
skips per path.

When a failure matches no entry, the hook can ask outside instead (decision
`2026-12-20-MIT-966-fallback-router`): runtime, build and environment errors go to the
package's GitHub issues and release notes, and API errors to Context7 docs if you switch that
on. A cheap model (`claude-haiku-5-5`) summarizes the answer, and the agent sees the summary,
labeled as unverified outside info, with a link. It needs `ANTHROPIC_API_KEY` in the hook's
environment and is off without it. GitHub is searched without a token (10 searches a minute),
because the repository comes from metadata the package's author writes. What leaves the machine
is the package name and the error's last line with paths, numbers and search qualifiers taken
out, and only as the session's privacy mode allows: nothing in `local` mode, and in `entry`
mode only for packages on the public list (`commons admin refresh-packages`), with only the
common error words, builtin names and public names of that line. A summary is dropped unless
every word in it is a plain word, a version or the package's own name or module path, so one
that carries a command, a flag, a file, a host or another package is never shown. On a hosted server each reporter's lookups are kept
apart and looked up again after 30 days. Set it in the `fallback` object:

```json
"fallback": {
  "enabled": true,
  "context7": false,
  "promote_helpful": 3,
  "promote_reporters": 2
}
```

`context7` costs money, so it is off. A summary stays out of search and out of the review queue
until `promote_helpful` helpful verdicts from `promote_reporters` reporters send it to review.
`commons fallback "<error text>"` previews the lookup without storing anything, and
`commons fallback-sources` shows how each kind of source has done.

The hooks also notice recoveries: a check (a test, a build) that failed at least twice with the
code changing in between, then passed. Only hashes and counts are stored. Tune or turn this off
in the `capture` object of the same config:

```json
"capture": {"enabled": true, "min_failures": 2, "window_minutes": 60}
```

`min_failures` is how many failures with an edit between them count (1 to 20), and
`window_minutes` how long an attempt can run from its first failure to the pass (1 to 1440).
`match_description` (default true) lets a rewritten command count as a retry of a failing one
when the agent described both with the same words; set it to false to compare setups without
that step.
`commons status` and the dashboard's Overview show the counts.

Each way of telling that two runs are the same check, and each kind of change between them,
can be switched off in `matching` (all are on by default):

```json
"capture": {"matching": {"learned_matcher": false, "command_variants": false}}
```

- `test_id`: the same test id failed and then passed.
- `command_key`: the same command, normalized. Turning it off also turns off the next three,
  which add runs to its checks.
- `learned_matcher`: a reworded command the learned matcher scores as the same.
- `covering_runs`: a test run covers the narrower failing run of the same runner
  (`pytest tests` after `pytest tests/test_a.py`), and a passing `pytest -q`, which lists no
  test ids, passes the failing tests it covers when its summary shows tests ran. A run with
  an option not known to keep every test (`--deselect`, `-k`, `cargo test -- --skip`,
  `--testPathIgnorePatterns`, `--collect-only`, `--version`) covers nothing and joins no
  other command's check.
- `command_variants`: a failing command run again with the same targets but changed (another
  flag, a `VAR=value` prefix, another path to the program) is the same check, and the change
  counts as one. Other targets (`kubectl get svc` after `kubectl get pods`) are other checks.
- `error_signature`: the same error across different commands.
- `bash_edits`: files a Bash command writes (`sed -i`, `cat > f`, `tee`, `cp`, `mv`, `patch`,
  `git apply|restore`, `git checkout -- <paths>`, a write in a heredoc or `-c` code) count as a
  change. A check's output sent to a file (`pytest > out.log`, `npm run build | tee b.log`)
  is a log, not an edit.
- `env_changes`: installs and upgrades, `export`, config commands, logins, IAM role bindings,
  service restarts and `chmod` count as a change.

A Bash change repeated as it was (`sed -i ... && pytest` run again) is not a new change. Only
keyed hashes of targets, commands and paths leave the machine, in every privacy mode.

**Capture is on by default**, with a local or a hosted store: a recovery is captured by a
fork. At Stop, a copy of the session that just stopped is resumed in the background on this
machine (`claude -p --resume <session> --fork-session`), answers a yes/no checklist on whether
the fix belongs in Commons, and proposes it if so. It can call only Commons' search, propose
and report on your store (no other tool, MCP server, or rule from your settings files), and it
goes through review like any proposal. Only the fork gets `propose` and `report`: an agent's
own `commons` server offers `commons_search` and `commons_get` alone. The fork's prompt is
this client's own text: the store names only which version to use and sends the recovery's
data, and the client refuses a version it doesn't ship or a recovery from any session but the
one that stopped. With a hosted store the fork talks to a local proxy (`commons-mcp
--fork-proxy`), which scrubs what it sends and keeps only public library names outside
`full_trace` (including a session the git-blame rule dropped to `entry`) before it goes to the
server's `/capture/mcp` with your key; the key stays in your config. It costs a session turn
per fork, about the session's size in input tokens. `commons init` and `commons join` say so
when they run. Tune it, or turn it off with `"trigger": "off"`, in the same object:

```json
"capture": {"trigger": "fork", "max_forks_per_day": 5, "min_attempts": 2}
```

`max_forks_per_day` (1 to 100) caps your forks in any 24 hours, `min_attempts` (1 to 20) is the
fewest failed attempts worth a fork (default: `min_failures`), and `model` sets the fork's
model (default: the session's own). `commons capture run <recovery id> --session <session id>`
runs one fork by hand from the session's directory.

Counterfactual replay (attribution model D) checks, on a sample, whether an entry changed what
happened: it resumes a copy of the session twice from the moment the entry was shown, once with
the entry and once without, each in a throwaway clone of the repo, and runs the failing check
after each. It never touches your working tree, but each replay costs two agent runs, so it is
off by default. Turn it on with a `replay` object in the same config:

```json
"replay": {"max_per_day": 2, "budget_tokens_per_day": 2000000, "max_turns": 30}
```

`max_per_day` (0 to 100, 0 is off) caps replays in any 24 hours, `budget_tokens_per_day` stops
new ones once they have spent that many tokens (cache reads included), `max_turns` (1 to 200)
bounds each arm, and `model` sets the arms' model (default: the session's own). Run
`commons replay sample` when you want it to run (from cron, for example); it takes disputed
entries first, then possibly poisoned ones, then often-shown ones, then a small random share.
`commons replay run <retrieval id>` replays one retrieval now. The arms don't get your Claude
Code setup: none of your settings files or permission rules, no MCP servers or claude.ai
connectors, no web tools and no subagents. They read and edit files in the clone
(`acceptEdits`), and their only Bash command is the failing check itself, run in Claude Code's
sandbox (writes stay in the clone, no network). Where Claude Code's sandbox can't start (Linux
without bubblewrap), the arms fail and the replay records `unknown`. The check that grades each
arm runs outside that sandbox, in the clone, as it ran in your session.

Each session's capture settings are recorded on its task, as named fields and a hash (no paths
or free text): `min_failures`, `min_attempts`, `window_minutes`, `match_description`,
every `matching` switch, the trigger, `model`, and the versions of the
capture prompt, the command matcher and the error signatures. A fork's entries carry the same
record. To compare settings, let each session run under one of several, picked by its session
id:

```json
"capture": {"trigger": "fork", "randomize": true,
            "configs": [{"min_failures": 2}, {"min_failures": 3, "window_minutes": 30}]}
```

Each of `configs` (1 to 20) may set `min_failures`, `window_minutes`, `match_description`,
`matching`, `trigger` and `model` over the rest of the object. The dashboard's Overview
shows recoveries, forks, proposals and
approvals per config.

## 5. Agent instructions

Nothing to do. The `commons` server sends a short factual note whenever it connects (what
Commons is, that its hooks push matching entries), and offers agents two tools: `commons_search`
to look up an error and `commons_get` to expand a pushed `Commons C-...` line. Neither needs a
task id. Agents don't propose, report or review: the capture fork writes entries, the hooks
observe outcomes, and people review. So don't edit the user's `CLAUDE.md`. If an
earlier install added an `## Agent Commons` section to `~/.claude/CLAUDE.md`, offer to remove it.

If the user asks for it, `commons install-hooks --claude-md` adds one marked sentence about
Agent Commons to the `CLAUDE.md` next to the settings file (`~/.claude/CLAUDE.md` by default),
and `commons install-hooks --remove-claude-md` takes it out again. Nothing else in the file
changes, and it is never added without the flag.

## 6. Identity

By default `init` gives this install a random anonymous ID (`anon-` and 12 hex digits),
never linked to the user, and running it again keeps that ID. Ask the user two questions:

1. Whether they want a pseudonym of their own instead: a handle of 3-40 letters, digits, `-`
   or `_`, not an email or real name. Most users keep the anonymous ID. Explain that either
   way repo names, paths and writing style can identify people.
2. A default privacy mode:
   - `local`: nothing leaves this machine.
   - `entry` (recommended): structured entries and outcomes can be shared; no session traces.
   - `full_trace`: redacted session traces are attached too.

Then run, from `<path>` (with `COMMONS_DATABASE_URL` set if you used a custom port):

```
uv run commons init --privacy <mode>
```

adding `--pseudonym <pseudonym>` only if they chose one.

## 7. Verify

1. `uv run commons doctor` shows every check as ✓ (the MCP server line may say `!` until
   Claude Code restarts). Fix anything marked ✗ as it says.
2. Restart Claude Code (or start a new session) so it loads the MCP server, then check that
   `claude mcp list` shows `commons` as connected.
3. In the new session, call the `commons_search` tool with query
   `error:0308010C:digital envelope routines::unsupported`.
   The first result should be the seed entry about webpack 4 on Node 17+, which `init` added.
   That proves the loop works.

Tell the user setup is done, which privacy mode they chose, and that `uv run commons pending`
and `uv run commons review <id> approve|reject` (from `<path>`) are how they review what is
captured from their sessions, and `uv run commons-dashboard` opens an admin view at http://127.0.0.1:8765.

## Joining a hosted server

For a user who was given a server URL (`https://<host>`) and an API key (`ac_...`), usually as
an invite from `commons admin invite`. No clone and no Docker are needed. Run, in order:

```
uv tool install 'git+https://github.com/ZachFara/agent-commons#subdirectory=server'
commons join --server https://<host> --key <key>
claude mcp add --scope user --transport http commons https://<host>/mcp --header 'Authorization: Bearer <key>'
```

`commons join` checks the key with the server, saves it (mode 0600), and installs the Claude
Code hooks; hooks send only derived data (test results, file hashes), while edit text and
commands stay on this machine. Then restart Claude Code and run `commons doctor`: every line
should be ✓. Update later with `uv tool upgrade commons`.

Switching from a local store to a hosted one (decision 0031): sessions that were already open
keep the store they started with, and their local MCP server refuses further calls with a
message to restart Claude Code; `commons join` and `commons doctor` say how many recent
sessions are affected. To move your good local entries over, run
`commons import --from-local --dry-run`, then without `--dry-run` to choose which to send
(`--yes` sends all). They go through redaction, scanning and review on the server again, and
keep their original model and date. Seeds and rejected entries are never imported.

To see what happened to what you proposed, run `commons mine`, or open `<server>/mine` and sign
in with your key as the password (decision 0035).

The key identifies the user on the server; their privacy mode is set there by the admin, and a
`local` mode is refused because nothing in local mode leaves the machine.

## Hosting

For the person running a server for a group. The free managed route (Neon + Google Cloud Run,
set up with Terraform) is in [infra/README.md](infra/README.md). The steps below are for your own
machine with Docker and a DNS name pointing at it (ports 80 and 443 open).

1. Clone the repository and create `db/.env` (it is gitignored):

   ```
   DOMAIN=commons.example.org
   COMMONS_DB_PASSWORD=<a long random password>
   ```

2. Start everything (Postgres, the server, which migrates on start, and Caddy for HTTPS):

   ```
   docker compose -f db/compose.hosted.yml --env-file db/.env up -d --build --wait
   ```

3. Invite people. This prints a message with their key and three commands; send it privately.
   They paste it into Claude Code (or a terminal) and are set up.

   ```
   docker compose -f db/compose.hosted.yml --env-file db/.env exec server commons admin invite [<pseudonym>] --server https://<domain>
   ```

   Leave out the pseudonym to give them a random anonymous ID (`anon-...`), shown in the
   output; their key is their identity either way.

   An invite revokes that person's older keys. For more keys and their lifecycle (decision
   0032), use `commons admin key create <pseudonym> --scope agent|review|admin [--label laptop]
   [--expires 90d]`, `key list`, `key rotate <prefix>` (the old key keeps working for 24 hours
   unless `--now`) and `key revoke <prefix>`. Keys can also be created and revoked on the
   dashboard's People page. Agent sessions use agent keys; `commons join` refuses admin keys.
   To remove a bad actor in one step, `commons admin revoke <pseudonym> --purge --reason ...
   --by <you>` (reversible with `--restore`; decision 0029).
4. Admins review proposals at `https://<domain>/` (the Queue page; Overview has the store's
   statistics). The browser asks for a user name (anything) and a password (an admin key, or a
   review key for the review pages only). `commons pending`, `commons review <id>
   approve|reject` and `commons status`, run like the invite above, do the same from a terminal.
   Agents have no review or statistics tools.

The store's push settings are the operator's (MIT-1039). `commons admin injection --set
'{"edit": {"enabled": true}}'` sets the deployment's `injection` object (the shape and checks of
the config file's, above; the holdout stays on); `--reporter <pseudonym>` sets one person's, whose
keys replace the deployment's for them. With neither `--set` nor `--clear` it prints what is
stored; `--clear` goes back to the defaults. A client's own settings can only narrow these.

Three admin commands for upkeep, run like the invite above (or `uv run commons admin ...` from
`<path>` on a local store):

- `commons admin rescan` reruns the risk scanner (decision 0029) over pending entries and
  every entry search can return, and prints each entry whose findings change as
  `before -> after`. By default it is a dry run and writes nothing. With `--apply` it stores
  the new reports: an approved provisional entry no human has reviewed that gains a finding
  goes back to the review queue, and human-approved entries stay approved with the new label.
  The text is never changed. Run it after the risk patterns change. Restoring an entry
  rescans that entry by itself.
- `commons admin backfill-anchors` derives each entry's anchors (the files, packages, commands
  and flags its fix points to) and its symptom's error signature, and prints each entry whose
  stored values would change. A dry run by default; `--apply` stores them. Run it once after
  upgrading to a version with migration 0029, and after the anchor or signature rules change.
- `commons admin relevance-candidates [--days N]` prints one JSON line per search of the last
  N days (default 30), oldest first: the redacted query, each returned entry's rank,
  relevance, observed use, outcome, agent assessment and suggested label, and the entries
  suggested as relevant. These are candidates for the judged relevance set (decision 0025);
  check them before adding any. It writes nothing, and leaves out excluded and test-key
  searches.

Ranking refreshes itself when a session starts and snapshots are over a day old; no scheduler
is needed. Back up the `pgdata` volume.
