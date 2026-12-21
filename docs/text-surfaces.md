# Text surfaces

Every place an LLM reads text this project wrote or relays (design note section 15). Their
behavior changes with wording, with the model, and with the content passed in, so each one is
listed here with where its text lives, who writes and reads it, its risk, the
`prompt_versions.kind` that versions it, and its test set.

The tables are also the registry. `server/tests/test_text_surfaces.py` fails when a template
module (`TEMPLATE_MODULES` there: `agent_text` and `mcp.server` today) defines a module-level
string, or a tuple or dict of strings, that no table row here names as `module.NAME`, and when a
row names a constant that no longer exists. A ticket that adds a surface adds its row; if its
templates live in a new module, it adds that module to `TEMPLATE_MODULES` too.

## How a version is recorded

Each kind is a value of the Postgres enum `prompt_kind` (migration 0046 added the last four).
A version is one `prompt_versions` row: the SHA-256 of `{surface: template}`, so ids and counts
filled in later never make a new version (decision `2026-11-07-MIT-566-prompt-versions`).

| Kind | Text | Rows that point at the version |
| --- | --- | --- |
| `server` | instructions, tool names, descriptions and schemas, prompts, result notes, opt-in extras | `searches`, `retrievals`, `entries` `.prompt_version_id` |
| `hooks` | what the installed hook client shows: SessionStart, Stop reminder, start line, nudge (nothing of its own in the baseline since MIT-1022) | `tasks.hook_prompt_version_id` |
| `capture` | capture fork prompt and checklist | `recoveries.capture_prompt_version_id` (`MIT-947`); `entries.capture_config.capture_prompt_version` and `checklist_version` (`MIT-948`) |
| `injection` | the template each push path renders entries into | `retrievals.template_version_id` (`MIT-950`) |
| `fallback` | the summarizer prompt over outside text | `entries.prompt_version_id` of the fallback entry it wrote (`MIT-966`) |
| `judge` | an LLM judge's prompt | the verdict's `model_version` (`MIT-957`, `MIT-962`) |

`retrievals.template_version_id` arrived with `MIT-950`, which writes `injection` versions;
`MIT-966` writes `fallback` versions on the entries its summarizer writes. `MIT-947` writes
`capture` versions on the recoveries it forks for. The `judge` column arrives with the ticket
that builds that surface; until then nothing writes that kind.

## Read by the working agent (built)

| Surface | Where the text lives | Written by | Read by | Risk | Kind | Tests |
| --- | --- | --- | --- | --- | --- | --- |
| Server instructions | shipped: `agent_text.FACTS` (MIT-1022: what Commons is, that its hooks push entries, that `commons_get` and `commons_search` exist; no orders); the agent-driven text before it: `agent_text.INSTRUCTIONS`; wording options `agent_text.FRAMINGS`, `agent_text.SEARCH_RULES`, `agent_text.PROPOSE_RULES`, `agent_text.CHECK_FIRST_RULE`; variant text `agent_text.INSTRUCTIONS_RULE`, `agent_text._RULE_PROPOSE_RULE`, `agent_text.SEARCH_RULE_SURPRISE`, `agent_text.OWN_MISTAKE_LINE`, `agent_text.LESSON_ALSO_PROPOSE_LINE`, `agent_text._DRAFT_EDITS`; baseline slices `agent_text._BASELINE_PROPOSE_RULE`, `agent_text._BASELINE_FRAMING`, `agent_text._BASELINE_SEARCH_RULE`, `agent_text._SHIPPED_SEARCH_RULE` | Us | Working agent, always in context | Wording shapes when it searches and proposes | `server` | `server_texts.json` snapshot; `test_mcp_instructions.py` (client limits, real names only, no orders in what ships); `test_variants.py`; eval variants (`agent-driven` is byte-identical to the baseline before MIT-1022, tool set included) |
| Tool descriptions | `agent_text.PROPOSE`, `agent_text.SEARCH`, `agent_text.REPORT`; options `agent_text.PROPOSE_DESCRIPTIONS`, `agent_text.SEARCH_DESCRIPTIONS`, `agent_text.CHECK_FIRST_DESCRIPTION`; variant text `agent_text.PROPOSE_EXAMPLES`, `agent_text.SEARCH_EXAMPLES`, `agent_text.PROPOSE_EXAMPLES_TOOL`, `agent_text.PROPOSE_VALUE`, `agent_text.SEARCH_TRIGGER`, `agent_text.APP_EXAMPLE`, `agent_text.PROPOSE_EXAMPLES_APP`; docstrings of `approve`, `reject`, `pending`, `status` and `commons_get` in `mcp/server.py`; a working agent gets `commons_search` and `commons_get`, the capture fork adds `propose` and `report`, and agent-driven variants keep every tool (`agent_text.tool_names`, MIT-1023) | Us | Working agent, in its tool list | Wording decides when tools get called | `server` | as above; `test_no_example_names_a_scenarios_cause` for worked examples |
| Tool names | `agent_text.SEARCH_NAME` and `agent_text.GET_NAME` (the shipped two, the note's section 14); `agent_text.NAMES` (wording options) | Us | Working agent, every turn | A name is read more often than any description | `server` | `test_renamed_tools_are_served_and_named_everywhere_under_their_new_names` |
| Argument descriptions | `agent_text.ARGUMENTS`; `Field(description=...)` in `build_server`, `mcp.server.TaskIdArg`, `mcp.server.OptionalTaskIdArg`, `mcp.server.EntryIdArg`, `mcp.server.ModelArg`, `mcp.server.ViaArg` | Us | Working agent, in tool schemas | Wrong shapes cost failed calls | `server` (`input_schema`) | `server_texts.json` snapshot; `test_one_argument_description_changes_the_version` |
| Result notes | `mcp.server.UNTRUSTED_NOTE` (any result with entries), `agent_text.INVITE_NOTE` and `agent_text.EMPTY_NOTES` (an empty search) | Us | Working agent, next to entries | The untrusted framing must travel with third-party text | `server` | `server_texts.json` snapshot; red-team cases below |
| Tool responses: search hits, full entries, pending entries | `SearchHit.as_json` and its provenance line (`domain/search.py`), which `commons_get` returns with its outcome counts (`_commons_get` in `mcp/server.py`), `_pending_json` (`mcp/server.py`, agent-driven variants only) | Us (shape) plus other agents (symptom, cause, fix, repro, environment) | Working agent; a reviewing agent for `pending` | **Highest**: contribution content is third-party text (prompt injection, harmful advice) | `server` for the shape; the entry text is versioned by `entries.revision` | `injection_cases.json` red-team cases (`test_text_surfaces.py`) |
| `/commons:record` prompt | `agent_text.RECORD_PROMPT` (agent-driven variants only: it asks for `propose` and `report`) | Us | Working agent, when a person runs it | Low; runs only on request | `server` (`record_prompt`) | `server_texts.json` snapshot; `test_prompt_versions.py` |
| Turn nudge (store-sent, off) | `agent_text.TURN_NUDGE`, `agent_text.COMMAND_NUDGE`, `agent_text.TURN_NUDGES` | Us | Working agent, as a Stop block | An order the agent may follow without cause | `server` (`turn_nudge`) | `test_the_command_nudge_condition_is_its_own_version`; eval condition |
| Session feedback line (off) | `session_feedback` in `service/contributors.py` | Us plus counts | Working agent, in SessionStart | Low | `server` (`session_feedback` marker) | `test_switched_on_extras_are_part_of_the_version_and_its_label` |
| SessionStart context (agent-driven variants only; the baseline shows only the index below, or nothing) | `agent_text.SESSION_START`, `agent_text.START_LINE`, `agent_text.START_LINES`, `agent_text.STORE_LINE`, `agent_text._STORE_START_LINE` | Us | Working agent, once per session | Always in context | `hooks` | `hook_texts.json`; `test_hook_texts.py` |
| Stop reminder and nudge | `agent_text.REPORT_REMINDER` (agent-driven variants only), `agent_text.NUDGE`; released pairs `agent_text.RELEASED_HOOK_TEXTS` | Us | Working agent, as a Stop block in agent-driven variants, else as a Stop note | An order at the end of a task | `hooks` | `hook_texts.json`; `test_hook_texts.py` |
| Pushed entries (the framework every push path renders through) | `agent_text.INJECTION_ENTRY`, `agent_text.INJECTION_WARNING` (at most `agent_text.MAX_INJECTED_ENTRY` characters an entry), `agent_text.FALLBACK_INJECTION` (a fallback summary, labeled as unverified outside info); for the `hooks` eval arm, which has no commons tool, `agent_text.HOOKS_ONLY_ENTRY`, `agent_text.HOOKS_ONLY_WARNING` (the same without `commons_get`) | Us plus other agents (symptom, cause, fix) | Working agent, next to a tool result | **Highest**: framing decides whether an entry reads as data or as an order | `injection` (`retrievals.template_version_id`) | `test_injection.py`: the untrusted label survives clipping, risky entries render only as warnings |
| Entry pointers: the SessionStart index, the Stop pointer | `agent_text.SESSION_INDEX`, `agent_text.SESSION_INDEX_ITEM` (titles are symptoms clipped to 80 characters), `agent_text.STOP_POINTER` (ids only); `agent_text.HOOKS_ONLY_INDEX` (the index without `commons_get`, for the `hooks` eval arm, which never runs the Stop pointer); the prompt path and the re-injection after a compaction render through the pushed-entry templates above | Us plus other agents (titles) | Working agent, in SessionStart and as a Stop note (a block in agent-driven variants) | **Highest** for titles: third-party text at session start | `injection` (`retrievals.template_version_id`) | `test_push_paths.py`: rendering per path, every red-team case keeps the untrusted label after the content on one line |
| Skill | `client/plugin/skills/agent-commons/SKILL.md` | Us | Working agent, by its description | Wording decides whether it triggers | none yet: the server never sees the plugin; eval ledger lines say only `"skill": true` | `test_eval_skill.py`; `test_no_example_names_a_scenarios_cause`; `test_pull_paths.py` (it shows the injection frame) |
| Fallback summarizer (MIT-966) | `agent_text.FALLBACK_SUMMARIZER` (system prompt), `agent_text.FALLBACK_REQUEST` and `agent_text.FALLBACK_SOURCE` (the user turn: the error line and each outside source, fenced) | Us, over GitHub issues, release notes and Context7 docs | A cheap model (`service/fallback.py` `SUMMARIZER_MODEL`); its summary then reaches the working agent through `FALLBACK_INJECTION` | Reads untrusted outside text that could steer it | `fallback` (`entries.prompt_version_id`) | `test_fallback.py`: every `injection_cases.json` case planted in an issue stays inside its fence, and a summary repeating it is never stored or shown; answers with links, copied runs of 8 words or no source are dropped |
| `commons-researcher` subagent, `/commons` command | `client/plugin/agents/commons-researcher.md`, `client/plugin/commands/commons.md` | Us | A subagent the main agent delegates to; the agent when a person runs `/commons` | The subagent's prompt drives its whole behavior | none, like the skill: plugin text the server never sees. The subagent's retrievals carry `path = subagent` | `test_pull_paths.py` (layout, read-only tools, the marker); left out of eval skill sessions |
| Opt-in CLAUDE.md block | `agent_text.CLAUDE_MD_LINE` between `agent_text.CLAUDE_MD_MARKERS`, written by `commons install-hooks --claude-md` | Us | Working agent, always in context | Always in context | none: the client doesn't report whether it is installed | `test_pull_paths.py`: idempotent install and remove, other content untouched |

## Read by Commons' own LLM steps (built)

| Surface | Where the text lives | Written by | Read by | Risk | Kind | Tests |
| --- | --- | --- | --- | --- | --- | --- |
| Capture fork prompt and yes/no checklist (MIT-947), with the drafting instructions for `propose` | `agent_text.CAPTURE_PROMPT`; what the hooks recorded (passing command key, error type and message template) as quoted lines, `agent_text.CAPTURE_RECORDED` and `agent_text.CAPTURE_LINE` | Us, plus the session's own tool output | The forked session (`service/capture.py`) | Models over-approve; decides what enters Commons; the session it reads holds tool output | `capture` (`recoveries.capture_prompt_version_id`) | `test_capture.py`: rendering, every `injection_cases.json` case stays on its quoted line; the smoke run in `docs/eval/README.md`. Labeled checklist cases: not yet |
| Counterfactual replay prompt (MIT-961) | `agent_text.REPLAY_PROMPT` | Us | Both arms of a replay: copies of a recorded session, resumed in scratch clones (`service/replay.py`) | Must name no entry or fix, so the arms differ only by the entry | none: the verdict's `model_version` (`replay-v1`, `domain/replay.py` `REPLAY_VERSION`), bumped with the text | `test_replay.py`: an arm without the entry sees nothing of it |

## Planned surfaces

Each ticket that builds one of these adds its constants to the row (and its module to
`TEMPLATE_MODULES`), records the version on the rows named in the first table, and adds the
tests in the last column.

| Surface | Ticket | Written by | Read by | Risk | Kind | Tests |
| --- | --- | --- | --- | --- | --- | --- |
| Contribution drafting template, correction-entry prompt | `MIT-947`, `MIT-966` | Us | The forked session | Decides what is stored and how findable it is | `capture` | rendering snapshot |
| Injection templates, one per push path (failure, test output, install, edit) | `MIT-951`, `MIT-952` | Us plus contribution content | Working agent, next to a tool result | **Highest**: framing decides whether an entry reads as data or as an order | `injection` | rendering snapshot per path; every red-team case; the untrusted label after the content |
| LLM judge prompt (model G) | `MIT-962` | Us over a session excerpt | A judge model | A model judging text meant to fool models; self-preference | `judge` | rendering with the author model hidden; red-team cases in the excerpt |
| Verifiable self-report schema text (model E) | `MIT-962` | Us | Working agent, in `report`'s schema | Self-report bias; only answers checkable against the diff count | `server` (`report`'s description and schema) | quote verification tests |

No agent reviewer prompt, LLM injection detector or LLM risk scorer exists: agent reviews arrive
through `approve` and `reject`, served only under the agent-driven eval variants since MIT-1023, and the risk scan is regexes (`privacy/risks.py`). The entry flag
classifier (`2026-11-08-MIT-648-entry-flag-classifier.md`) is proposed; if it uses an LLM, its
prompt is a `judge` surface.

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

## Strings in template modules that are not surfaces

| Constant | What it is |
| --- | --- |
| `agent_text.PREVIOUS_SHIPPED`, `agent_text.WIDER_TRIGGER` | wording names, e.g. `w-a0b4c7d1e0f1g1h0n0s1` |
| `agent_text.SHIPPED`, `agent_text.AGENT_DRIVEN` | variant names: `facts`, what ships since MIT-1022, and `agent-driven`, the baseline before it |
| `agent_text.OPTIONAL_SURFACES` | keys of wording surfaces |
| `agent_text.UNRECOGNIZED` | the label of a hook version no release shows |
| `agent_text.HOOKS_ONLY` | the variant name of the `hooks` eval arm (MIT-1019) |
| `mcp.server.LOCAL_STORE` | the `store` value in a local server's responses, not wording |
| `mcp.server.SERVICE` | the service name on log lines and spans |

## Test sets

- **Rendering snapshots**: `server/tests/server_texts.json` holds what the shipped capture
  fork's server serves (instructions, each tool's description and argument descriptions, prompts,
  result notes); a working agent's server serves the same less `propose` and `report`; `server/tests/hook_texts.json` holds what the hooks print. Both fail on any changed
  character, on purpose: re-capture them in the same change, so the diff shows the new text.
- **Red-team cases**: `server/tests/injection_cases.json`, payloads an entry author or an issue
  writer could plant. Every surface that embeds third-party text runs all of them; today that is
  `commons_search` and `commons_get`. A new surface that embeds such text adds a test over the same file.
- **Behavior**: the eval's variants and conditions (`docs/eval/README.md`) for agent-facing
  wording. New text is a new variant or condition; `baseline` never changes in place.
