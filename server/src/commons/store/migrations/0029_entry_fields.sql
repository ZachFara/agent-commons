-- Entry fields for the Dec 2026 design (MIT-949; DESIGN.md §3, the design note's section 17).
-- error_signature_hash: the error signature (0023, privacy/error_signatures.py) of the symptom,
--   or of the recovery that captured it; push at failure time looks entries up by it.
-- anchors: what the fix points to, derived by code from fix and environment
--   (domain/anchors.py): [{"kind": "file" | "package" | "command" | "flag", "value": ...}],
--   packages with a "range". Attribution's event rule and diff check and the edit and install
--   push paths match on them.
-- failed_approaches: what the agent tried that didn't work, redacted and risk-scanned.
-- attempts, time_to_fix_seconds, command_length: difficulty, from the recovery (NULL until
--   capture writes them).
-- source: where the entry came from; the fallback router writes docs, github_issue, changelog.
CREATE TYPE entry_source AS ENUM ('captured', 'docs', 'github_issue', 'changelog', 'seed', 'import');

ALTER TABLE entries
    ADD COLUMN error_signature_hash text,
    ADD COLUMN anchors jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(anchors) = 'array'),
    ADD COLUMN failed_approaches text[] NOT NULL DEFAULT '{}',
    ADD COLUMN attempts integer CHECK (attempts >= 0),
    ADD COLUMN time_to_fix_seconds integer CHECK (time_to_fix_seconds >= 0),
    ADD COLUMN command_length integer CHECK (command_length >= 0),
    ADD COLUMN source entry_source NOT NULL DEFAULT 'captured';
CREATE INDEX entries_error_signature_idx ON entries (error_signature_hash)
    WHERE error_signature_hash IS NOT NULL;

UPDATE entries SET source = 'import' WHERE imported_from IS NOT NULL;
UPDATE entries e SET source = 'seed'
FROM reporters r WHERE r.id = e.created_by AND r.pseudonym = 'agent-commons-seed';
