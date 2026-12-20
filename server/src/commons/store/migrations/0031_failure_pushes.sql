-- Push at failure (MIT-951): a failure or test_output push records the error signature hash
-- it answered (privacy/error_signatures.py; already sent beside failed test runs in every
-- mode), so a session is pushed entries for a signature once, however often it fails.
ALTER TABLE retrievals ADD COLUMN error_signature_hash text;
CREATE INDEX retrievals_task_signature_idx ON retrievals (task_id, error_signature_hash)
    WHERE error_signature_hash IS NOT NULL;

-- counted_retrievals is SELECT *, whose columns froze when it was last created.
CREATE OR REPLACE VIEW counted_retrievals AS SELECT * FROM retrievals WHERE NOT excluded;
