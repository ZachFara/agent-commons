-- Every Bash call the hooks see, as a normalized key (MIT-942): data is {key, key_version,
-- exit_code, is_test, at}, plus description_sha256 when the agent gave the call a
-- description, and the redacted description itself only in full_trace. The raw command stays
-- in the local spool (decision 0016). No counted_ view reads task_events.
ALTER TYPE task_event_kind ADD VALUE 'command_run';
