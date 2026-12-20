-- Push at prompts, session start, compaction and Stop (MIT-953).

-- A prompt the user submitted: the task-segment boundary the recovery detector splits episodes
-- on. data is {prompt_sha256, at}: the prompt's text never reaches a task event (decision 0024).
ALTER TYPE task_event_kind ADD VALUE IF NOT EXISTS 'prompt';

-- The failing check that cued a push: the command_run event of its last failed run. After a
-- compaction, entries are re-injected only while the latest run of that command still fails.
ALTER TABLE retrievals
    ADD COLUMN check_event_id uuid REFERENCES task_events (id) ON DELETE SET NULL;
CREATE INDEX retrievals_check_event_idx ON retrievals (check_event_id);

-- counted_retrievals is SELECT *, whose columns froze when it was last created.
CREATE OR REPLACE VIEW counted_retrievals AS SELECT * FROM retrievals WHERE NOT excluded;
