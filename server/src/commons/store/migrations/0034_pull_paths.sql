-- Pull paths (MIT-954): `commons_get` expands a pushed pointer into the full entry. Its
-- retrievals row points at the push that showed the entry in the same task, so the per-path
-- report can tell a pointer the agent followed from one it ignored.
ALTER TABLE retrievals
    ADD COLUMN pointed_by uuid REFERENCES retrievals (id) ON DELETE SET NULL;
CREATE INDEX retrievals_pointed_by_idx ON retrievals (pointed_by);

-- counted_retrievals is SELECT *, whose columns froze when it was last created (0030).
CREATE OR REPLACE VIEW counted_retrievals AS SELECT * FROM retrievals WHERE NOT excluded;
