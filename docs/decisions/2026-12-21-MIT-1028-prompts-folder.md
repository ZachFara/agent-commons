# One prompts folder, a version ID per prompt, and an agent reviewer
Status: Proposed
Date: 2026-12-21

Context: Zach's note, section 15: "Keep every prompt, template, description and rubric in one
`prompts/` folder in the repo, each with a version ID", and "Record the version used on every
row: ... reviewer prompts in `agent_reviews`". The text lived as Python constants in
`service/agent_text.py`, `mcp/server.py` and `domain/judge.py`; the plugin's skill, subagent and
command had no version; no agent reviewer prompt existed.

Decision:
1. **The folder is `server/src/commons/prompts/`**, inside the package, so the installed hook
   client and the hosted server read the same files the repo holds (a root `prompts/` would not
   ship in the wheel). One TOML file per kind of version (`server`, `hooks`, `injection`,
   `capture`, `fallback`, `judge`, `review`, plus `replay`), keys holding the exact text. The
   plugin's texts live under `prompts/plugin/`; `client/plugin/` keeps byte-equal copies,
   because Claude Code loads a plugin from its own directory. A test fails while they differ.
2. **Version ID**: the first 12 hex characters of the SHA-256 of a prompt's canonical JSON,
   listed in `prompts/versions.json` and checked by a test, so every wording change shows as a
   changed ID in review. Rows keep recording the per-kind `prompt_versions` hash (MIT-566).
3. **Python names the texts, it doesn't hold them.** `agent_text` and the other modules bind
   names to keys and build variants; a test fails on a long string literal at their top level or
   a literal `description=`. Short labels and the anchors a variant swaps text at stay in code.
4. **The agent reviewer** follows the LLM judge (decision 2026-12-20-MIT-962): `commons
   agent-review prompt <entry>` renders the prompt with yes/no rubric items for one entry, its
   proposer and model left out; any model answers; `commons agent-review record <entry>
   --model <id>` stores an agent review: approve only when every item is yes (unclear or
   missing is no), else reject naming each no. The review records the `review` prompt version
   (new `prompt_kind` value, migration 0068) and `reviews.score`, the share of yes answers. It
   is a provisional agent review like `approve`/`reject`; a human confirms later.
   The entry sits between `<entry TOKEN>` fences with a fresh random token per render that no
   field contains, and answer-block tags inside a field are defused. Only the `<answers>` block
   that ends the reply counts; it must hold exactly one bare `key: yes|no` line per item, else
   every item is no, and a repeated or conflicting key is no. The judge's lenient parser is not
   reused: an entry could plant `key: yes` lines a quoting reply repeats.

Consequences: editing a prompt means editing a TOML file and re-capturing `versions.json` (and
the server or hook snapshots when that text is served). The served text is byte-identical to
before this change. Running the reviewer is left to the operator, as with the judge, so the
choice of provider and what leaves the machine stays theirs; it runs against the local store.
