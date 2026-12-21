-- Recovery detection sees Bash (MIT-1033).
-- env_change: a Bash command changed the environment later runs see (an install, a config
-- or login command, a role binding, a service restart, export, chmod). data is
-- {change_sha256, agent_id?}: those commands' text hashed with the install's key, never the text.
-- A file_change a Bash command made carries tool = 'Bash'; command_run data may carry `scopes`
-- (keyed hashes of a test run's targets and their ancestors), `setup` (a keyed hash of its
-- launchers, assignments, program path and key) and `target` (a keyed hash of a non-test key
-- without its options). No counted_ view reads task_events.
ALTER TYPE task_event_kind ADD VALUE IF NOT EXISTS 'env_change';
-- A changed version of a failing non-test command passed (capture.matching.command_variants).
ALTER TYPE recovery_match ADD VALUE IF NOT EXISTS 'command_variant';
