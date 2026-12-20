-- The injection framework (MIT-950): every way an entry reaches an agent writes a retrievals
-- row saying which path it took. `search` is the existing MCP tool; the push paths are hooks
-- that put entries into the agent's context; `mcp_get` and `subagent` are pull paths.
ALTER TABLE retrievals
    ADD COLUMN path text NOT NULL DEFAULT 'search' CHECK (path IN (
        'search', 'failure', 'test_output', 'install', 'edit', 'prompt', 'session_index',
        'stop', 'compaction', 'mcp_get', 'subagent'
    )),
    -- false when the holdout withheld an entry that would have been injected
    ADD COLUMN injected boolean NOT NULL DEFAULT true,
    -- the injection template version that rendered it (NULL for search)
    ADD COLUMN template_version_id uuid REFERENCES prompt_versions (id),
    -- what it added (or would have added) to the agent's context; NULL for search
    ADD COLUMN tokens_injected integer CHECK (tokens_injected >= 0),
    -- the search that returned it; NULL for pushes, for rows from before this migration and
    -- once retention (decision 0033) has deleted the search
    ADD COLUMN search_id uuid REFERENCES searches (id) ON DELETE SET NULL;
CREATE INDEX retrievals_search_idx ON retrievals (search_id);

-- Injection templates are their own version kind: the server owns and renders them.
ALTER TYPE prompt_kind ADD VALUE IF NOT EXISTS 'injection';

-- counted_retrievals is SELECT *, whose columns froze when 0010 created it.
CREATE OR REPLACE VIEW counted_retrievals AS SELECT * FROM retrievals WHERE NOT excluded;

-- A push's cue is local session text (a command's output, a prompt): its rows keep the
-- redacted query only in full_trace (DESIGN.md §6), so only searches must have one.
ALTER TABLE retrievals
    ALTER COLUMN query DROP NOT NULL,
    ADD CONSTRAINT retrievals_search_query CHECK (path <> 'search' OR query IS NOT NULL);
