# Text surfaces

Every place an LLM reads text this project wrote or relays (design note section 15). Their
behavior changes with wording, with the model, and with the content passed in, so each one is
listed here with where its text lives, who writes and reads it, its risk, the
`prompt_versions.kind` that versions it, and its test set.

## Where the text lives

Every prompt, template, description and rubric is in one folder,
`server/src/commons/prompts/` (MIT-1028): one TOML file per kind of version, and under
`plugin/` the skill, subagent and command texts the Claude Code plugin ships. Python modules
only name them and build variants from them (`service/agent_text.py`, `mcp/server.py`,
`domain/judge.py`, `domain/reviews.py`). Short labels stay in code: variant and wording names,
the CLAUDE.md block markers, the anchors a variant swaps text at.

The tables are also the registry. `server/tests/test_text_surfaces.py` fails when a prompt in the
folder (`<file>.toml:<key>` for each top-level key, `plugin/<path>` for each plugin text) has no
row naming it, when a row names a prompt that is gone, when a template module holds a string
literal of 40 characters or more at its top level or a literal `description=`, and when the
plugin's copies in `client/plugin/` differ from `prompts/plugin/`.

## Version IDs

Each prompt has a version ID: the first 12 hex characters of the SHA-256 of its canonical JSON,
listed in `prompts/versions.json`. The test fails when a text changes and the file doesn't, so a
wording change shows up in review as a changed ID; re-capture it with `version_ids()` from the
test module.

Rows record versions per kind. Each kind is a value of the Postgres enum `prompt_kind` (migration
0046 added four, 0068 `review`). A version is one `prompt_versions` row: the SHA-256 of
`{surface: template}`, so ids and counts filled in later never make a new version (decision
`2026-11-07-MIT-566-prompt-versions`).

| Kind | Text | Rows that point at the version |
| --- | --- | --- |
| `server` | instructions, tool names, descriptions and schemas, prompts, result notes, opt-in extras | `searches`, `retrievals`, `entries` `.prompt_version_id`; an agent review through `approve`/`reject` (`reviews.prompt_version_id`) |
| `hooks` | what the installed hook client shows: SessionStart, Stop reminder, start line, nudge (nothing of its own in the baseline since MIT-1022) | `tasks.hook_prompt_version_id` |
| `capture` | capture fork prompt and checklist | `recoveries.capture_prompt_version_id` (`MIT-947`); `entries.capture_config.capture_prompt_version` and `checklist_version` (`MIT-948`) |
| `injection` | the template each push path renders entries into | `retrievals.template_version_id` (`MIT-950`) |
| `fallback` | the summarizer prompt over outside text | `entries.prompt_version_id` of the fallback entry it wrote (`MIT-966`) |
| `judge` | the LLM judge's prompt and rubric | the verdict's `model_version` (`<hash>/<judge model>`, `MIT-962`) |
| `review` | the agent reviewer's prompt and rubric | `reviews.prompt_version_id` of the agent review it produced, with `reviews.score` (`MIT-1028`) |

The plugin's texts have no kind: the server never sees the plugin. Their version IDs are in
`versions.json`.

## Read by the working agent (built)

| Surface | Where the text lives | Written by | Read by | Risk | Kind | Tests |
| --- | --- | --- | --- | --- | --- | --- |
| Server instructions | shipped: `server.toml:facts` (MIT-1022: what Commons is, that its hooks push entries, that `commons_get` and `commons_search` exist; no orders); the agent-driven text before it: `server.toml:instructions`, whose paragraphs are option 0 of the wording options `server.toml:framings`, `server.toml:search_rules`, `server.toml:propose_rules`; check-first rule `server.toml:check_first_rule`; variant text `server.toml:rule_propose_rule`, `server.toml:search_rule_surprise`, `server.toml:own_mistake_line`, `server.toml:lesson_also_propose_line` | Us | Working agent, always in context | Wording shapes when it searches and proposes | `server` | `server_texts.json` snapshot; `test_mcp_instructions.py` (client limits, real names only, no orders in what ships); `test_variants.py`; eval variants (`agent-driven` is byte-identical to the baseline before MIT-1022, tool set included) |
| Tool descriptions | `server.toml:propose`, `server.toml:search`, `server.toml:report`; options `server.toml:propose_examples_tool`, `server.toml:propose_value`, `server.toml:search_trigger`, `server.toml:check_first_description`; variant text `server.toml:propose_examples`, `server.toml:search_examples`, `server.toml:app_example`; `approve`, `reject`, `pending`, `status` and `commons_get` in `server.toml:tools`; a working agent gets `commons_search` and `commons_get`, the capture fork adds `propose` and `report`, and agent-driven variants keep every tool (`agent_text.tool_names`, MIT-1023) | Us | Working agent, in its tool list | Wording decides when tools get called | `server` | as above; `test_no_example_names_a_scenarios_cause` for worked examples |
| Tool names | `server.toml:search_name` and `server.toml:get_name` (the shipped two, the note's section 14); `server.toml:names` (wording options) | Us | Working agent, every turn | A name is read more often than any description | `server` | `test_renamed_tools_are_served_and_named_everywhere_under_their_new_names` |
| Argument descriptions | `server.toml:argument` (per tool in its subtables: `argument.propose`, `argument.report`, `argument.applied`, `argument.approve`, `argument.reject`); wording options `server.toml:argument_options` | Us | Working agent, in tool schemas | Wrong shapes cost failed calls | `server` (`input_schema`) | `server_texts.json` snapshot; `test_one_argument_description_changes_the_version` |
| Result notes | `server.toml:untrusted_note` (any result with entries), `server.toml:invite_note` (an empty search, agent-driven variants) | Us | Working agent, next to entries | The untrusted framing must travel with third-party text | `server` | `server_texts.json` snapshot; red-team cases below |
| Tool responses: search hits, full entries, pending entries | `SearchHit.as_json` and its provenance line (`domain/search.py`, built from the entry's counts), which `commons_get` returns with its outcome counts (`_commons_get` in `mcp/server.py`), `_pending_json` (`mcp/server.py`, agent-driven variants only) | Us (shape) plus other agents (symptom, cause, fix, repro, environment) | Working agent; a reviewing agent for `pending` | **Highest**: contribution content is third-party text (prompt injection, harmful advice) | `server` for the shape; the entry text is versioned by `entries.revision` | `injection_cases.json` red-team cases (`test_text_surfaces.py`) |
| `/commons:record` prompt | `server.toml:record_prompt`, described by `server.toml:record_description` (agent-driven variants only: it asks for `propose` and `report`) | Us | Working agent, when a person runs it | Low; runs only on request | `server` (`record_prompt`) | `server_texts.json` snapshot; `test_prompt_versions.py` |
| Turn nudge (store-sent, off) | `server.toml:turn_nudge`, `server.toml:command_nudge` (`agent_text.TURN_NUDGES` picks one) | Us | Working agent, as a Stop block | An order the agent may follow without cause | `server` (`turn_nudge`) | `test_the_command_nudge_condition_is_its_own_version`; eval condition |
| Session feedback line (off) | `session_feedback` in `service/contributors.py`, built from counts | Us plus counts | Working agent, in SessionStart | Low | `server` (`session_feedback` marker) | `test_switched_on_extras_are_part_of_the_version_and_its_label` |
| SessionStart context (agent-driven variants only; the baseline shows only the index below, or nothing) | `hooks.toml:session_start`, `hooks.toml:start_line`, `hooks.toml:start_lines` (wording options), `hooks.toml:store_line` | Us | Working agent, once per session | Always in context | `hooks` | `hook_texts.json`; `test_hook_texts.py` |
| Stop reminder and nudge | `hooks.toml:report_reminder` (agent-driven variants only), `hooks.toml:nudge`; released pairs `agent_text.RELEASED_HOOK_TEXTS` | Us | Working agent, as a Stop block in agent-driven variants, else as a Stop note | An order at the end of a task | `hooks` | `hook_texts.json`; `test_hook_texts.py` |
| Pushed entries (the framework every push path renders through) | `injection.toml:entry`, `injection.toml:warning` (at most `agent_text.MAX_INJECTED_ENTRY` characters an entry), `injection.toml:fallback` (a fallback summary, labeled as unverified outside info); for the `hooks` eval arm, which has no commons tool, `injection.toml:hooks_only_entry`, `injection.toml:hooks_only_warning` (the same without `commons_get`) | Us plus other agents (symptom, cause, fix) | Working agent, next to a tool result | **Highest**: framing decides whether an entry reads as data or as an order | `injection` (`retrievals.template_version_id`) | `test_injection.py`: the untrusted label survives clipping, risky entries render only as warnings |
| Entry pointers: the SessionStart index, the Stop pointer | `injection.toml:session_index`, `injection.toml:session_index_item` (titles are symptoms clipped to 80 characters), `injection.toml:stop` (ids only); `injection.toml:hooks_only_index` (the index without `commons_get`, for the `hooks` eval arm, which never runs the Stop pointer); the prompt path and the re-injection after a compaction render through the pushed-entry templates above | Us plus other agents (titles) | Working agent, in SessionStart and as a Stop note (a block in agent-driven variants) | **Highest** for titles: third-party text at session start | `injection` (`retrievals.template_version_id`) | `test_push_paths.py`: rendering per path, every red-team case keeps the untrusted label after the content on one line |
| Skill | `plugin/skills/agent-commons/SKILL.md`, copied to `client/plugin/` | Us | Working agent, by its description | Wording decides whether it triggers | none: the server never sees the plugin; its version ID is in `versions.json`, and eval ledger lines say only `"skill": true` | `test_eval_skill.py`; `test_no_example_names_a_scenarios_cause`; `test_pull_paths.py` (it shows the injection frame) |
| Fallback summarizer (MIT-966) | `fallback.toml:system` (system prompt), `fallback.toml:request` and `fallback.toml:source` (the user turn: the error line and each outside source, fenced) | Us, over GitHub issues, release notes and Context7 docs | A cheap model (`service/fallback.py` `SUMMARIZER_MODEL`); its summary then reaches the working agent through `injection.toml:fallback` | Reads untrusted outside text that could steer it | `fallback` (`entries.prompt_version_id`) | `test_fallback.py`: every `injection_cases.json` case planted in an issue stays inside its fence, and a summary repeating it is never stored or shown; answers with links, copied runs of 8 words or no source are dropped |
| `commons-researcher` subagent, `/commons` command | `plugin/agents/commons-researcher.md`, `plugin/commands/commons.md`, copied to `client/plugin/` | Us | A subagent the main agent delegates to; the agent when a person runs `/commons` | The subagent's prompt drives its whole behavior | none, like the skill: version IDs in `versions.json`. The subagent's retrievals carry `path = subagent` | `test_pull_paths.py` (layout, read-only tools, the marker); left out of eval skill sessions |
| Opt-in CLAUDE.md block | `server.toml:claude_md_line` between `agent_text.CLAUDE_MD_MARKERS`, written by `commons install-hooks --claude-md` | Us | Working agent, always in context | Always in context | none: the client doesn't report whether it is installed | `test_pull_paths.py`: idempotent install and remove, other content untouched |

## Read by Commons' own LLM steps (built)

| Surface | Where the text lives | Written by | Read by | Risk | Kind | Tests |
| --- | --- | --- | --- | --- | --- | --- |
| Capture fork prompt and yes/no checklist (MIT-947), with the drafting instructions for `propose` | `capture.toml:prompt`; what the hooks recorded (passing command key, error type and message template) as quoted lines, `capture.toml:recorded` and `capture.toml:line`; the environment this machine observed for the session (OS family, locked versions of the libraries the repo declares or the recorded lines name), labeled `capture.toml:os_label` and `capture.toml:library_label` (MIT-1044) | Us, plus the session's own tool output | The forked session (`service/capture.py`) | Models over-approve; decides what enters Commons; the session it reads holds tool output | `capture` (`recoveries.capture_prompt_version_id`) | `test_capture.py`: rendering, every `injection_cases.json` case stays on its quoted line; `test_capture_observed.py`: the observed lines, a planted library name stays on its line; the smoke run in `docs/eval/README.md`. Labeled checklist cases: not yet |
| Correction-entry prompt (MIT-1030): "the docs for X say this, but in version Y you actually need that" | `capture.toml:correction` (in the capture prompt: pass `docs_say` when the fix contradicts the docs), `fallback.toml:correction` (after the summarizer's system prompt: add `docs_say` when the picked source says the docs are wrong); `server.toml:argument` holds `propose`'s `docs_say` description | Us | The forked session; the fallback summarizer | Decides which entries are stored as corrections; the fallback's reads untrusted outside text | `capture` and `fallback` (the same rows as their prompts) | `test_capture.py`: the prompt asks for it and its version covers it; `test_fallback.py`: a `docs_say` breaking the summary rules drops the summary, a correction is stored; `test_correction_entries.py`: `docs_say` is redacted, risk-scanned, kept by edits, erased on deletion and shown to agents only on a correction; `test_agent_review.py`: the reviewer sees it inside the fence |
| Agent reviewer prompt and rubric (MIT-1028) | `review.toml:prompt` and `review.toml:rubric` (yes/no items: external cause, specific, consistent, safe, private, data only); `commons agent-review prompt <entry id>` renders it, `commons agent-review record <entry id> --model <id>` stores the answers | Us, over an entry another agent wrote (its proposer and model left out) | Any model the operator gives it, as with the judge | Decides what gets approved; reads third-party text | `review` (`reviews.prompt_version_id`, with `reviews.score`, the share of yes answers) | `test_agent_review.py`: every `injection_cases.json` case and a fence-and-answers escape planted in an entry stays inside its random-token fence; only the final `<answers>` block counts, malformed blocks answer nothing, repeated or conflicting keys are no; approved only on all yes |
| LLM judge prompt (model G, MIT-962) | `judge.toml:prompt`, `judge.toml:rubric`, `judge.toml:placeholder` (what replaces the entry's id and author in the excerpt) | Us over a session excerpt | A judge model the operator runs (`commons judge`) | A model judging text meant to fool models; self-preference | `judge` (the verdict's `model_version`) | `test_llm_judge.py`: rendering with the author model hidden |
| Counterfactual replay prompt (MIT-961) | `replay.toml:prompt` | Us | Both arms of a replay: copies of a recorded session, resumed in scratch clones (`service/replay.py`) | Must name no entry or fix, so the arms differ only by the entry | none: the verdict's `model_version` (`replay-v1`, `domain/replay.py` `REPLAY_VERSION`), bumped with the text | `test_replay.py`: an arm without the entry sees nothing of it |

## Planned surfaces

Each ticket that builds one of these adds its prompts to the folder and a row above, records the
version on the rows named in the kinds table, and adds the tests in the last column.

| Surface | Ticket | Written by | Read by | Risk | Kind | Tests |
| --- | --- | --- | --- | --- | --- | --- |
| Contribution drafting template | `MIT-947` | Us | The forked session | Decides what is stored and how findable it is | `capture` | rendering snapshot |
| Injection templates, one per push path (failure, test output, install, edit) | `MIT-951`, `MIT-952` | Us plus contribution content | Working agent, next to a tool result | **Highest**: framing decides whether an entry reads as data or as an order | `injection` | rendering snapshot per path; every red-team case; the untrusted label after the content |
| Verifiable self-report schema text (model E) | `MIT-962` | Us | Working agent, in `report`'s schema | Self-report bias; only answers checkable against the diff count | `server` (`report`'s description and schema) | quote verification tests |

No LLM injection detector or LLM risk scorer exists: the risk scan is regexes
(`privacy/risks.py`). The entry flag classifier (`2026-11-08-MIT-648-entry-flag-classifier.md`)
is proposed; if it uses an LLM, its prompt is a `judge` surface.

Two more conditional surfaces from note section 15 have no ticket. The extractor prompt is the
alternative to the capture fork; `MIT-947` builds the fork instead, and an extractor would be a
`capture` surface. No end-of-session vote question is planned: model F (`MIT-962`) reads the
existing `agent_assessment` in `report`, which is versioned as `server`; a vote question added
later would be `hooks` if the Stop hook asks it, or `server` if a tool does.

## LLM-written text our code relies on

Not an LLM reading our text, but an LLM's text driving our decisions, so it gets the same
scrutiny: the Bash tool's `description` field, used to match commands (`MIT-946`), and the
symptom, cause and fix a capture fork writes (`MIT-947`), used for retrieval, duplicate checks
and the diff check.

## Eval-only text

Scenario and GitHub-task prompts under `tools/eval/` are read by agents only in eval runs.
Ledger lines carry the variant's `agent_text.fingerprint`, which pins the server and hook text a
result came from; the scenario files are versioned by git.

## Test sets

- **Rendering snapshots**: `server/tests/server_texts.json` holds what the shipped capture
  fork's server serves (instructions, each tool's description and argument descriptions, prompts,
  result notes); a working agent's server serves the same less `propose` and `report`; `server/tests/hook_texts.json` holds what the hooks print. Both fail on any changed
  character, on purpose: re-capture them in the same change, so the diff shows the new text.
  `prompts/versions.json` fails the same way for every prompt in the folder.
- **Red-team cases**: `server/tests/injection_cases.json`, payloads an entry author or an issue
  writer could plant. Every surface that embeds third-party text runs all of them; today that is
  `commons_search`, `commons_get`, `pending`, the capture fork, the fallback summarizer and the
  agent reviewer. A new surface that embeds such text adds a test over the same file.
- **Behavior**: the eval's variants and conditions (`docs/eval/README.md`) for agent-facing
  wording. New text is a new variant or condition; `baseline` never changes in place.
