-- The randomized holdout in production (MIT-958, decision 2026-12-20-MIT-958-holdout).

-- The rate the holdout drew this push at. NULL when no draw was made: `search` and the pull
-- paths, risky warnings (never held out), and rows from before this migration. 0 when the
-- client's config turned the holdout off, which the status command flags.
ALTER TABLE retrievals
    ADD COLUMN holdout_rate double precision CHECK (holdout_rate BETWEEN 0 AND 1);

-- counted_retrievals is SELECT *, whose columns froze when 0010 created it.
CREATE OR REPLACE VIEW counted_retrievals AS SELECT * FROM retrievals WHERE NOT excluded;

-- The agent never saw a held-out entry, so no verdict on that retrieval may credit it,
-- whichever model writes it (the diff check copied from its outcome included).
CREATE FUNCTION held_out_never_credited() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.used_for_credit AND NOT (SELECT injected FROM retrievals WHERE id = NEW.retrieval_id)
    THEN
        NEW.used_for_credit := false;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER attribution_verdicts_held_out_never_credited
    BEFORE INSERT OR UPDATE ON attribution_verdicts
    FOR EACH ROW EXECUTE FUNCTION held_out_never_credited();

UPDATE attribution_verdicts v SET used_for_credit = false FROM retrievals r
WHERE r.id = v.retrieval_id AND NOT r.injected AND v.used_for_credit;
