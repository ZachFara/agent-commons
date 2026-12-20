-- Held-out retrievals get no counted outcome (MIT-991). The agent never saw a held-out entry,
-- so an outcome on that retrieval would credit or blame the entry for a session it had no part
-- in. Stop no longer writes one; this hides the ones written before, and any written later,
-- from everything that reads counted outcomes (ranking, decay, trust, status, insights).
-- The held-out arm's figures come from its `holdout` verdict instead.
CREATE OR REPLACE VIEW counted_outcomes AS
    SELECT o.* FROM outcomes o JOIN retrievals r ON r.id = o.retrieval_id
    WHERE NOT o.excluded AND NOT r.excluded AND r.injected;
