-- A fork's entry is pushed on the error signature its recovery's hooks observed (MIT-1043).
-- observed_signature: that signature's error type and message template, set when capture
--   (store/recoveries.py finish_capture) took error_signature_hash from the recovery instead
--   of the symptom; NULL when the hash is the symptom's own. Review pages show it, so a
--   reviewer sees what the entry is pushed on. An edit that changes the symptom clears it.
-- The hash is a key a hosted client reports, so it is taken only when consistent with the
-- entry: the error type appears in the symptom as a whole token and, when the event has a
-- message template, every word of the template (placeholders dropped) is a word of the
-- symptom and the hash is the one those fields give. finish_capture applies the same rule.
-- Without a template the hash can't be checked; a failure push then counts it only for an
-- entry a human reviewed.
ALTER TABLE entries
    ADD COLUMN observed_signature jsonb CHECK (jsonb_typeof(observed_signature) = 'object');

-- recoveries.capture_task_id: the task the fork proposes under, kept from the first
-- capture-begin, and capture_started_at, when that was. Only entries proposed under it
-- since then, pending or provisionally approved and not human-reviewed, take the recovery's
-- signature at capture-finish, which accepts only a `forked` recovery.
ALTER TABLE recoveries
    ADD COLUMN capture_task_id uuid,
    ADD COLUMN capture_started_at timestamptz;
-- `SELECT *` views freeze their columns: re-create it so it shows the new one.
CREATE OR REPLACE VIEW counted_recoveries AS SELECT * FROM recoveries WHERE NOT excluded;

-- Existing fork entries no human has reviewed (pending, or provisionally approved), from the
-- recovery that links them (no begin was recorded before this); kinds compared as text: a
-- fresh database adds enum values in this same transaction. Human-reviewed entries keep
-- their key: no reviewer saw the new one.
UPDATE entries e SET error_signature_hash = o.sig->>'hash',
    observed_signature = jsonb_build_object('error_type', o.sig->>'error_type',
        'message_template', coalesce(o.sig->>'message_template', ''))
FROM recoveries r
CROSS JOIN LATERAL (
    SELECT f.data->'error_signature' AS sig FROM task_events f
    WHERE f.task_id = r.task_id AND f.kind::text = 'test_run' AND f.created_at <= r.passed_at
      AND f.data->'error_signature'->>'hash' = ANY(r.error_signature_hashes)
    ORDER BY f.created_at DESC LIMIT 1
) o
WHERE r.captured_entry_id = e.id AND e.trigger_type::text = 'fork' AND e.deleted_at IS NULL
  AND NOT e.human_reviewed
  AND (e.status::text = 'pending' OR (e.status::text = 'approved' AND e.provisional))
  AND coalesce(o.sig->>'error_type', '') <> ''
  AND o.sig->>'error_type' ~ '^[A-Za-z_]([A-Za-z0-9_.]*[A-Za-z0-9_])?( [A-Za-z0-9_.]*[A-Za-z0-9_])*$'
  AND e.symptom ~ ('(^|[^[:alnum:]_])' || replace(o.sig->>'error_type', '.', '\.')
      || '($|[^[:alnum:]_])')
  AND (coalesce(o.sig->>'message_template', '') = '' OR (
      tsvector_to_array(to_tsvector('english',
          regexp_replace(o.sig->>'message_template', '<\w+>', ' ', 'g')))
        <@ tsvector_to_array(to_tsvector('english', e.symptom))
      AND left(encode(sha256(convert_to(concat_ws(E'\n', o.sig->>'error_type',
          o.sig->>'message_template', coalesce(o.sig->>'library', '')), 'UTF8')), 'hex'), 16)
        = o.sig->>'hash'
  ));
