-- Difficulty per error signature (MIT-964; the design note's section 10).
--
-- abandoned_checks: a check that failed at least `capture.min_failures` times with the code
-- changing between attempts and never passed (its episode ended at a user prompt, ran past
-- `capture.window_minutes`, or is still failing). One row per error signature the episode
-- failed with. Difficulty treats it as censored: the problem took at least `attempts`. Stop
-- re-derives the task's set every turn, so a row whose check passes later is deleted (and
-- becomes a recovery). Only hashes and counts, like recoveries (0025).
CREATE TABLE abandoned_checks (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    task_id uuid NOT NULL REFERENCES tasks (id),
    error_signature_hash text NOT NULL,
    attempts integer NOT NULL CHECK (attempts >= 1),
    first_failed_at timestamptz NOT NULL,
    last_failed_at timestamptz NOT NULL CHECK (last_failed_at >= first_failed_at),
    subagent boolean NOT NULL,
    excluded boolean NOT NULL DEFAULT false,
    UNIQUE (task_id, error_signature_hash, first_failed_at)
);
CREATE INDEX abandoned_checks_signature_idx ON abandoned_checks (error_signature_hash);
CREATE TRIGGER abandoned_checks_set_updated_at BEFORE UPDATE ON abandoned_checks
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Counts read this view, never the table, so excluded rows (test keys) drop out (0030).
CREATE VIEW counted_abandoned_checks AS SELECT * FROM abandoned_checks WHERE NOT excluded;

-- Marking a task as test traffic excludes its abandoned checks too (only `excluded`).
ALTER TABLE corrections DROP CONSTRAINT corrections_target_table_check;
ALTER TABLE corrections ADD CONSTRAINT corrections_target_table_check
    CHECK (target_table IN (
        'outcomes', 'retrievals', 'searches', 'doc_lookups', 'recoveries', 'abandoned_checks'
    ));

-- What `commons rank` computed per error signature, replaced on every run (ranking/difficulty.py):
-- episodes (recoveries plus abandoned checks) and how many were solved; mean_attempts, the
-- Kaplan-Meier restricted mean of model-adjusted attempts; difficulty, that mean shrunk toward
-- the global one (empirical Bayes); the median seconds from first failure to pass.
CREATE TABLE signature_difficulty (
    error_signature_hash text PRIMARY KEY,
    computed_at timestamptz NOT NULL,
    episodes integer NOT NULL CHECK (episodes >= 1),
    solved integer NOT NULL CHECK (solved BETWEEN 0 AND episodes),
    mean_attempts double precision NOT NULL,
    difficulty double precision NOT NULL,
    median_seconds_to_fix double precision
);
