-- The fallback on a miss (MIT-966): when no entry matches a failure, the hook asks an outside
-- source (GitHub issues, release notes, docs), stores a model's summary of the answer as a
-- provisional pending entry, and injects it on the `fallback` path.
ALTER TABLE retrievals DROP CONSTRAINT retrievals_path_check;
ALTER TABLE retrievals ADD CONSTRAINT retrievals_path_check CHECK (path IN (
    'search', 'failure', 'test_output', 'install', 'edit', 'prompt', 'session_index',
    'stop', 'compaction', 'mcp_get', 'subagent', 'fallback'
));

CREATE TYPE fallback_source AS ENUM ('github_issue', 'changelog', 'docs');

-- One row per error signature the fallback looked up: the cache, so each error is asked about
-- once, and the source of the entry it wrote, so sources can be scored. A lookup that found
-- nothing has no entry and is retried after a week.
CREATE TABLE fallback_lookups (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    signature text NOT NULL UNIQUE,  -- hash of error kind, package and normalized error line
    error_kind text NOT NULL CHECK (error_kind IN ('api', 'runtime')),
    package text NOT NULL,  -- <ecosystem>:<name>, e.g. pypi:numpy
    entry_id uuid REFERENCES entries (id) ON DELETE CASCADE,
    source fallback_source,
    url text,
    CHECK ((entry_id IS NULL) = (source IS NULL) AND (source IS NULL) = (url IS NULL))
);
CREATE INDEX fallback_lookups_entry_idx ON fallback_lookups (entry_id);
CREATE TRIGGER fallback_lookups_set_updated_at BEFORE UPDATE ON fallback_lookups
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
