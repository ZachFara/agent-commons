# Environment generalization and a minimum-contributors rule before sharing
Status: Proposed
Date: 2026-12-19

Context: Stripping names isn't enough. A combination of environment details (internal
package names, an unusual version mix, paths, host names) can identify a company, and
companies will ban contributing without a real guarantee (Agent Commons note, section 5).
Follows decision 0014: `local` decides where a write goes. This record decides what an
entry's `environment` may hold once it reaches a shared store, and what a reader sees of it.

Decision:
1. **Generalize on every write into a shared store.** `privacy.environment.generalize_environment`
   is pure and keeps only:
   - `language`: family and major.minor (`"Python 3.11.7 (CPython)"` -> `"python 3.11"`;
     `"python3.12"` and `"Node.js 20.x"` parse too, as `"python 3.12"` and `"node 20"`).
   - `tool`: the same, only if the tool is a public package or a common tool (`COMMON_TOOLS`).
     An uncommon tool is dropped even when it is the only versioned key: an internal CLI's
     name can identify the company. With nothing versioned left, the propose is rejected and
     asks for the language with its version, as for internal libraries only. `cron` and
     `cronie` are in `COMMON_TOOLS` so the shipped propose example (`"cronie 1.7.2"`) still
     works on a shared store.
   - `os`: the family only (`linux`, `macos`, `windows`), else dropped.
   - `libraries`: public packages at major.minor. The library the fix is about (the one the fix
     text, then the cause, names first) keeps its exact release, without a local suffix such
     as `+acme.3`, even off the list: its name is already in the shared text.
   - Everything else (paths, host names, org names, harness details) is dropped. Internal
     packages are dropped, not replaced by a `<private package>` marker: the marker would
     carry no version, and entry edits revalidate the environment, which requires versions.
   If nothing versioned survives (say, internal libraries only), the propose is rejected and
   the agent is told to add the language with its version. It runs inside `propose` when the process serves a hosted store, which covers agents
   proposing to the hosted server and `commons import --from-local` (decision 0031). A local
   store keeps everything. Private pools (MIT-969) call the same function on promotion.
2. **Search logs** keep no environment in `entry` mode already (decision 0024, enforced by a
   check constraint), which is stronger than generalizing it, so they are unchanged.
   `full_trace` keeps the redacted environment, as that mode's users chose.
3. **Minimum contributors (k).** An environment is shown whole only once at least k distinct
   reporters have entries with exactly that environment (`COMMONS_MIN_CONTRIBUTORS`, default
   3). Otherwise readers see a coarser one: language family and OS family. This applies to
   hosted search results, the hosted dashboard's entry page, and `commons export` (always).
   The review queue shows the stored entry: reviewers judge exactly what is kept. Entries
   stored before this change hold raw environments, which are almost always unique, so they
   show coarse.
4. **Public packages** are an offline list in `public_packages`, replaced from the registries'
   top lists (PyPI's top 15,000 by hugovk, npm's high-impact list by wooorm) by
   `commons admin refresh-packages`, at most once a day unless `--force`. Production runs it
   nightly after retention. Generalization only reads the table: no network call in a hook or
   a request. Until the first refresh the table is empty and only the fix library survives.
5. **No per-name registry lookups, so no negative cache (open question for Zach).** Asking
   PyPI or npm whether `acme-billing-core` exists sends the internal name to a third party,
   the leak this ticket exists to stop. A public package outside the top lists is dropped
   unless the fix names it.

Consequences: a shared entry no longer carries anything that names a machine or a company,
and a rare combination can't be read back from search, the dashboard or an export. The cost
is detail: libraries outside the top lists vanish from shared environments, and the version
factor in search (decision 0025) has fewer libraries to compare. The k-rule counts reporters
per exact environment with one query per call; if entries grow into the hundreds of
thousands, the count wants an index or a stored generalized tuple. `commons export` is
entries only for now; outcomes, ranking snapshots and hashed reporter ids (DESIGN §8) come
with the full export.
