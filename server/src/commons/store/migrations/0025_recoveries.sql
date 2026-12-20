-- Recoveries (MIT-945, DESIGN.md §5): the same check failed at least twice with the code
-- changing between attempts, then passed. Stop detects them from the task's events and stores
-- one row per recovery, and one per flaky check (a pass with no change since the last failure).
-- Only hashes and counts: the check's key, error signatures and changed paths are hashed in
-- every privacy mode. A row is written in the store the session's hooks use, so a local
-- session's recoveries never leave the machine.

-- A user prompt starts a new segment of the task: attempts never span two prompts.
ALTER TYPE task_event_kind ADD VALUE IF NOT EXISTS 'prompt';

CREATE TYPE recovery_check_kind AS ENUM ('test', 'command');
-- How the failing and passing runs were matched to the same check, most reliable first.
CREATE TYPE recovery_match AS ENUM ('test_id', 'command_key', 'error_signature');
CREATE TYPE capture_status AS ENUM ('pending', 'skipped', 'forked', 'captured', 'declined', 'failed');

CREATE TABLE recoveries (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    task_id uuid NOT NULL REFERENCES tasks (id),
    check_kind recovery_check_kind NOT NULL,
    check_key_hash text NOT NULL,
    matched_by recovery_match NOT NULL,
    attempts integer NOT NULL CHECK (attempts >= 1),  -- failures with a code change between
    first_failed_at timestamptz NOT NULL,
    passed_at timestamptz NOT NULL CHECK (passed_at >= first_failed_at),
    error_signature_hashes text[] NOT NULL DEFAULT '{}',
    file_path_hashes text[] NOT NULL DEFAULT '{}',  -- files changed while it was failing
    command_length integer NOT NULL,  -- of the passing command's key: a difficulty proxy
    flaky boolean NOT NULL,
    searched boolean NOT NULL,  -- the task searched Commons while the check was failing
    subagent boolean NOT NULL,
    captured_entry_id uuid REFERENCES entries (id) ON DELETE SET NULL,
    capture_status capture_status NOT NULL,
    excluded boolean NOT NULL DEFAULT false,
    -- Stop reads the whole task each turn; a recovery it already stored is skipped.
    UNIQUE (task_id, check_key_hash, passed_at)
);
CREATE INDEX recoveries_passed_idx ON recoveries (passed_at);
CREATE TRIGGER recoveries_set_updated_at BEFORE UPDATE ON recoveries
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Counts read this view, never the table, so excluded rows (test keys) drop out (0030).
CREATE VIEW counted_recoveries AS SELECT * FROM recoveries WHERE NOT excluded;

-- Corrections may target recoveries (only `excluded`, which the domain enforces), so marking a
-- task as test traffic excludes its recoveries too (0030).
ALTER TABLE corrections DROP CONSTRAINT corrections_target_table_check;
ALTER TABLE corrections ADD CONSTRAINT corrections_target_table_check
    CHECK (target_table IN ('outcomes', 'retrievals', 'searches', 'doc_lookups', 'recoveries'));
