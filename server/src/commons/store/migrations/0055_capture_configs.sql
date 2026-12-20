-- Capture configs (MIT-948): which capture settings produce useful contributions.
-- capture_config: the allow-listed settings in effect (`domain/recoveries.CAPTURE_RECORD_FIELDS`:
--   min_failures, window_minutes, trigger_type, capture_prompt_version, checklist_version,
--   matcher_version, error_signature_version, model), never paths or free text from a config.
-- capture_config_hash: SHA-256 of their canonical JSON, for grouping.
-- Stop records them on the task (a session randomized with `capture.randomize` gets its
-- assigned config); a capture fork's entries copy their recovery's task's.
ALTER TABLE tasks
    ADD COLUMN capture_config jsonb CHECK (jsonb_typeof(capture_config) = 'object'),
    ADD COLUMN capture_config_hash text CHECK (capture_config_hash ~ '^[0-9a-f]{64}$'),
    ADD CONSTRAINT tasks_capture_config_hashed
        CHECK ((capture_config IS NULL) = (capture_config_hash IS NULL));
ALTER TABLE entries
    ADD COLUMN capture_config jsonb CHECK (jsonb_typeof(capture_config) = 'object'),
    ADD COLUMN capture_config_hash text CHECK (capture_config_hash ~ '^[0-9a-f]{64}$'),
    ADD CONSTRAINT entries_capture_config_hashed
        CHECK ((capture_config IS NULL) = (capture_config_hash IS NULL));

CREATE INDEX tasks_capture_config_hash_idx ON tasks (capture_config_hash)
    WHERE capture_config_hash IS NOT NULL;
CREATE INDEX entries_capture_config_hash_idx ON entries (capture_config_hash)
    WHERE capture_config_hash IS NOT NULL;
