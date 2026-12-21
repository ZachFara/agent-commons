-- The model that sent the agent's report (MIT-1012), as searches and entries record theirs.
-- NULL when no report came: hooks alone wrote the outcome, or it predates this column.
ALTER TABLE outcomes ADD COLUMN reported_by_model uuid REFERENCES models (id);

-- Re-create so the frozen `o.*` picks up the new column (AGENTS.md, Learned).
CREATE OR REPLACE VIEW counted_outcomes AS
    SELECT o.* FROM outcomes o JOIN retrievals r ON r.id = o.retrieval_id
    WHERE NOT o.excluded AND NOT r.excluded AND r.injected;
