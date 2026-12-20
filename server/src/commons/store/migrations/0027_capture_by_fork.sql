-- Capture by fork (MIT-947, decision 2026-12-19-MIT-941-hook-driven-capture). At a recovery,
-- Stop forks the session and the copy decides whether to propose (`service/capture.py`).
-- entries.trigger_type: what started the write. `agent` is a working agent's own `propose`,
--   `fork` a capture fork's; `stop_hook`, `extractor` and `manual` are reserved for those
--   capture routes (design note section 17). Code sets it from `source` on insert.
-- capture_cost: what the fork spent, from its `claude -p --output-format json` result: tokens
--   in, out, cache reads and cache creation, cost and duration. On the recovery too, since most
--   forks propose nothing and the cache question needs their numbers as well.
-- recoveries.capture_prompt_version_id: the `capture` text the fork read (docs/text-surfaces.md).
CREATE TYPE entry_trigger AS ENUM (
    'agent', 'fork', 'stop_hook', 'extractor', 'fallback', 'manual', 'seed', 'import'
);

ALTER TABLE entries
    ADD COLUMN trigger_type entry_trigger NOT NULL DEFAULT 'agent',
    ADD COLUMN capture_cost jsonb CHECK (jsonb_typeof(capture_cost) = 'object');

UPDATE entries SET trigger_type = 'import' WHERE imported_from IS NOT NULL;
UPDATE entries e SET trigger_type = 'seed'
FROM reporters r WHERE r.id = e.created_by AND r.pseudonym = 'agent-commons-seed';
-- A database that already has fallback entries (0045 ran before this file) marks them too; on
-- a fresh database `entries.source` doesn't exist yet and the fallback code sets it.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'entries' AND column_name = 'source'
    ) THEN
        EXECUTE 'UPDATE entries SET trigger_type = ''fallback'' '
            'WHERE source::text IN (''docs'', ''github_issue'', ''changelog'')';
    END IF;
END $$;

ALTER TABLE recoveries
    ADD COLUMN capture_cost jsonb CHECK (jsonb_typeof(capture_cost) = 'object'),
    ADD COLUMN capture_prompt_version_id uuid REFERENCES prompt_versions (id);
-- `SELECT *` views freeze their columns: re-create it so it shows the new ones.
CREATE OR REPLACE VIEW counted_recoveries AS SELECT * FROM recoveries WHERE NOT excluded;
