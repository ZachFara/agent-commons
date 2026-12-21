-- The data model fields of Zach's note, section 17, that the schema lacked (MIT-1027).
-- Fields the note names differently stay as they are; DESIGN.md §3 maps them.

-- SHA-256 of the normalized content (each of symptom, cause and fix lowercased, whitespace
-- collapsed), for finding duplicates. convert_to is only STABLE because an encoding could
-- change; the database's is fixed, so the hash is IMMUTABLE as a generated column needs.
CREATE FUNCTION entry_content_hash(symptom text, cause text, fix text) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
  SELECT encode(sha256(convert_to(array_to_string(ARRAY(
    SELECT btrim(regexp_replace(lower(field), '\s+', ' ', 'g'))
    FROM unnest(ARRAY[symptom, cause, fix]) AS field), E'\n'), 'UTF8')), 'hex')
$$;

ALTER TABLE entries
  -- NULL once deleted: the content is gone.
  ADD COLUMN content_hash text GENERATED ALWAYS AS (
    CASE WHEN deleted_at IS NULL THEN entry_content_hash(symptom, cause, fix) END) STORED,
  -- The shape of the entry's content; a migration that changes it bumps the default and
  -- migrates rows by this number.
  ADD COLUMN schema_version integer NOT NULL DEFAULT 1,
  -- `public`, or a company's private pool id (pools are planned, M5).
  ADD COLUMN pool text NOT NULL DEFAULT 'public',
  -- The check that went from failing to passing, as `<check kind>: <command key>`.
  ADD COLUMN verification text,
  -- The fix's library at the version it was verified on (`name==version`); fixed_in stays
  -- the upper bound a retirement sets.
  ADD COLUMN applies_to_versions text,
  -- The agent that wrote it: harness and its version, and whether a subagent. The model
  -- stays in created_by_model.
  ADD COLUMN author_agent jsonb,
  -- The risk scanner (decision 0029) as numbers beside its labels: 1 when a pattern of the
  -- kind matched, 0 when none did, NULL when never scanned. Its prompt-injection kinds are
  -- the ones written to steer the reading agent.
  ADD COLUMN risk_score double precision GENERATED ALWAYS AS (
    CASE WHEN (risk_report->>'scanned')::boolean THEN jsonb_path_exists(risk_report,
      '$.findings[*] ? (@.kind != "agent_directed" && @.kind != "invisible_unicode")')::int
    END) STORED,
  ADD COLUMN prompt_injection_score double precision GENERATED ALWAYS AS (
    CASE WHEN (risk_report->>'scanned')::boolean THEN jsonb_path_exists(risk_report,
      '$.findings[*] ? (@.kind == "agent_directed" || @.kind == "invisible_unicode")')::int
    END) STORED,
  -- Which detector produced the scores, its version and when it ran, so scores of different
  -- detector versions aren't mixed. NULL until a scan records it: `commons admin rescan --apply`
  -- re-stamps every entry whose version is missing or out of date.
  ADD COLUMN injection_check jsonb;

-- The agent a retrieval was shown to: harness and its version, and whether a subagent. The
-- model stays in model_id.
ALTER TABLE retrievals ADD COLUMN using_agent jsonb;
-- SELECT * views freeze their columns (0010): recreate it to show the new one.
CREATE OR REPLACE VIEW counted_retrievals AS SELECT * FROM retrievals WHERE NOT excluded;

-- An agent review's harness (and whether a subagent), its model and the prompt version it
-- was served.
ALTER TABLE reviews
  ADD COLUMN agent jsonb,
  ADD COLUMN model_id uuid REFERENCES models (id),
  ADD COLUMN prompt_version_id uuid REFERENCES prompt_versions (id);

-- Backfill what is known (kind as text: a fresh database adds the enum value in this same
-- transaction). Forks resume the main session in Claude Code.
UPDATE entries SET author_agent = '{"harness": "claude-code", "subagent": false}'
WHERE trigger_type = 'fork';
UPDATE entries e SET verification = concat_ws(': ', r.check_kind::text,
  (SELECT t.data->>'key' FROM task_events t WHERE t.task_id = r.task_id
   AND t.kind::text = 'command_run' AND t.created_at = r.passed_at LIMIT 1))
FROM recoveries r WHERE r.captured_entry_id = e.id;
-- Push paths are Claude Code hooks; the commons-researcher subagent marks its pulls.
UPDATE retrievals SET using_agent = CASE WHEN path = 'subagent'
  THEN '{"subagent": true}'::jsonb ELSE '{"harness": "claude-code"}'::jsonb END
WHERE path IN ('failure', 'test_output', 'install', 'edit', 'prompt', 'session_index',
  'stop', 'compaction', 'fallback', 'subagent');
