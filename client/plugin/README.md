# Agent Commons plugin (not installed yet)

A Claude Code plugin with the Agent Commons hooks, a skill (decision 0034, step 4), the
`commons-researcher` subagent and the `/commons` command (`MIT-954`). It is
**not part of the install** until an eval shows the skill beats the shipped wording on both
models with no new proposals on the control scenarios. Until then, `commons join` installs the
hooks and the MCP server as before.

To try it: `claude --plugin-dir client/plugin` after `commons join`. The MCP server still needs the
`claude mcp add` line from the invite, because its key is personal.

The skill, subagent and command texts are copies of `server/src/commons/prompts/plugin/`, where
every prompt lives with its version ID (`versions.json`). Edit them there and copy them here;
`test_text_surfaces.py` fails while the two differ.
