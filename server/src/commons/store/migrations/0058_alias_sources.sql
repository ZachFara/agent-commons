-- Where each alias came from (MIT-989): a merge records the exact wording it copied from the
-- duplicate into the canonical entry. Deleting an entry takes back only the aliases it supplied
-- and no other live source still supplies, never another contributor's wording.
CREATE TABLE alias_sources (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    canonical_id uuid NOT NULL REFERENCES entries (id),
    source_entry_id uuid NOT NULL REFERENCES entries (id),
    alias text NOT NULL,
    UNIQUE (canonical_id, source_entry_id, alias)
);
CREATE INDEX alias_sources_source_entry_id_idx ON alias_sources (source_entry_id);
CREATE TRIGGER alias_sources_set_updated_at BEFORE UPDATE ON alias_sources
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Existing aliases: a merged duplicate (superseded by the canonical entry, with the merge's
-- "duplicate of <id>" review) supplied its current symptom. Wording no merge accounts for is
-- recorded as the canonical entry's own, so no deletion but the canonical entry's removes it.
INSERT INTO alias_sources (canonical_id, source_entry_id, alias)
SELECT DISTINCT c.id, d.id, d.symptom
FROM entries d JOIN entries c ON c.id = d.superseded_by
WHERE d.symptom = ANY(c.aliases)
  AND EXISTS (SELECT 1 FROM reviews r WHERE r.entry_id = d.id AND r.reason = 'duplicate of ' || c.id);

INSERT INTO alias_sources (canonical_id, source_entry_id, alias)
SELECT DISTINCT c.id, c.id, a.alias
FROM entries c CROSS JOIN LATERAL unnest(c.aliases) AS a (alias)
WHERE NOT EXISTS (
    SELECT 1 FROM alias_sources s WHERE s.canonical_id = c.id AND s.alias = a.alias
);
