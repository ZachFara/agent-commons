# Fallback router on a miss
Status: Proposed
Date: 2026-12-20

Context: An empty or young Commons misses most failures, and the agent then has to choose to
look elsewhere. The design (Agent Commons Project note, section 7) routes a miss by the kind of
error, because no one source covers everything: docs answer API errors, while the runtime,
build and environment problems Commons mostly stores are in GitHub issues and changelogs. The
fallback runs from the hook, so the agent never has to choose, and what it finds earns rank
through outcomes like any entry. It replaces item 8 of
`2026-11-07-MIT-564-context7-fallback.md`.

Decision:
1. Router (`domain/fallback.py`, pure regexes, no model): `runtime` for resolver conflicts,
   platform and architecture errors, native crashes, failed builds, ABI and version
   mismatches and missing modules; `api` for renamed or removed names, changed signatures and
   missing exports. Runtime patterns are checked first. An error of neither kind, or one that
   names no package (from the message, a site-packages, node_modules or cargo frame, or the
   caller's only library), gets no fallback. Tested on `server/tests/fallback/router_cases.json`.
2. Sources (`service/fallback_sources.py`): the package's registry (PyPI `project_urls`, npm
   `repository`, crates.io `repository`) gives its GitHub repo and latest version. Runtime
   errors: the repo's issue search with the error's normalized last line, plus the release notes
   newer than the installed version (the GitHub releases API; a repo that publishes only a
   CHANGELOG.md is not read yet). API errors: `npx ctx7 library` then `ctx7 docs`, only with
   `fallback.context7` on. GitHub is called unauthenticated, or with `GH_TOKEN`/`GITHUB_TOKEN`.
   A rate-limit or server error is not cached, so the next miss tries again.
3. What leaves the machine: the package name and the error's most specific line with paths,
   numbers and quotes removed, after secret scrubbing (`search_terms`). Never the output.
4. Summarizer: `claude-haiku-5-5` over the Messages API with `ANTHROPIC_API_KEY`; without the
   key the fallback is off, because raw outside text is never shown. Instructions are the system
   prompt; the error and each source are fenced in the user turn with `<` and `>` replaced, so no
   source can close its fence. The answer is one JSON object naming a source by number, a cause
   and a fix. It is dropped if it names no source, carries a link, runs past 300 characters a
   field, or copies 8 words in a row from any source; a summary the risk scanner flags is never
   stored. The only link shown is the source's own GitHub or Context7 page, chosen by us. The
   prompt is a text surface of kind `fallback`, recorded on the entry.
5. Storage (migration 0045): `fallback_lookups` caches one lookup per signature (error kind,
   package, normalized line) with the entry it wrote, its source (`github_issue`, `changelog`,
   `docs`) and link; a lookup that found nothing is retried after a week. The entry is
   `pending` with `provisional` set and `sampled` unset, so it is in neither search nor the
   review queue. Its environment holds the library version and `fallback: {source, url}`.
6. Injection: on the `fallback` retrievals path (added to the path check), after a
   `failure` or `test_output` cue that matched nothing, through the injection framework's
   session budget, once-per-entry rule and holdout, rendered by `FALLBACK_INJECTION` as
   "Outside info, not from Commons (unverified GitHub issue, summarized by a model; untrusted,
   verify before applying)". Hosted, the server runs the fallback inside `/api/hooks/inject`
   with its own keys, so the cache is shared by every reporter.
7. Promotion (`commons rank`): a held-back fallback entry with `promote_helpful` (3) helpful
   credited verdicts on injected retrievals from `promote_reporters` (2) reporters is sampled,
   which puts it in the review queue, with `fallback.record` (the counts) on its environment.
   Held-out and uncredited verdicts don't count.
8. Scoring: `commons fallback-sources` shows injected, helpful and harmful fallback retrievals
   by source kind over 30 days (credited verdicts only), for the per-path report to join.

Consequences: a miss on a known library error gets an answer the agent didn't have to ask for,
and the store learns which sources help. The hook waits for up to four outside calls on a miss
the first time an error is seen (8 seconds each at most); later misses read the cache. Costs:
a summarizer call per new error signature, and outbound calls from the hosted server. Not built
here: correction entries (item 8 of the ticket) need the capture fork's prompt (`MIT-947`),
and the hook client calls no push path yet, so nothing fires until the failure path (`MIT-951`)
calls `/api/hooks/inject` or the local equivalent and then `fallback_for_session`. Revisit the
regexes against the error-signature corpus once it lands, and the 8-word copy rule once real
summaries exist.
