-- Deletion (decision 2026-12-19-MIT-968-deletion): a contributor, or an admin for a company,
-- erases entries. The row keeps its id, domains, statuses and a coarse environment so
-- aggregates hold; every text field is emptied, and the database refuses a deleted entry with
-- text in it. Deletions are logged by entry id only, so a restore can re-apply them.
ALTER TABLE entries ADD COLUMN deleted_at timestamptz;
ALTER TABLE entries ADD CONSTRAINT entries_deleted_text_erased CHECK (
    deleted_at IS NULL
    OR (symptom = '' AND cause = '' AND fix = '' AND repro IS NULL AND aliases = '{}')
);

CREATE TABLE deletions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    requested_by text NOT NULL,  -- pseudonym of the contributor or admin who deleted
    entry_ids uuid[] NOT NULL CHECK (cardinality(entry_ids) > 0)
);
CREATE TRIGGER deletions_set_updated_at BEFORE UPDATE ON deletions
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();
