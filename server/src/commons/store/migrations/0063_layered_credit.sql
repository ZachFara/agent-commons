-- Layered credit (MIT-1024; design note section 16, "First version: the layered setup").
-- Rule: nothing that affects credits, rankings or retirement rests on what an agent says.

-- 1. The diff check (B) decides only on an outcome a hook observed. An outcome the agent
-- reported (`outcome_source` agent, or none) leaves `check_passed` null, so the verdict is
-- unknown and credits nothing. The agent's claim still goes to its own, never credited,
-- `self_report` verdict. Otherwise as in 0036.
CREATE OR REPLACE FUNCTION write_outcome_verdicts(o outcomes) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    used_share double precision := CASE o.used
        WHEN 'yes' THEN 1 WHEN 'partial' THEN 0.5 WHEN 'no' THEN 0 END;
    passed boolean := CASE
        WHEN o.evidence->>'outcome_source' IS DISTINCT FROM 'hook' THEN NULL
        WHEN o.outcome IN ('tests_passed', 'error_resolved', 'user_accepted') THEN true
        WHEN o.outcome IN ('unknown', 'abandoned') THEN NULL
        ELSE false END;
    claimed text := o.evidence->>'agent_outcome';
    claim_passed boolean := CASE
        WHEN claimed IN ('tests_passed', 'error_resolved', 'user_accepted') THEN true
        WHEN claimed IN ('tests_failed', 'error_persisted', 'user_rejected') THEN false END;
BEGIN
    INSERT INTO attribution_verdicts (
        retrieval_id, attribution_model, model_version, result, diff_match, check_passed,
        used_for_credit, evidence, created_at
    ) VALUES (
        o.retrieval_id, 'diff_check', 'outcomes-v1',
        CASE WHEN used_share = 0 THEN 'ignored'
             WHEN used_share IS NULL OR passed IS NULL THEN 'unknown'
             WHEN passed THEN 'helpful' ELSE 'harmful' END::verdict_result,
        used_share, passed, true,
        jsonb_strip_nulls(jsonb_build_object(
            'outcome', o.outcome, 'outcome_source', o.evidence->'outcome_source'
        )),
        o.created_at
    ) ON CONFLICT (retrieval_id, attribution_model, model_version) DO UPDATE SET
        result = EXCLUDED.result, diff_match = EXCLUDED.diff_match,
        check_passed = EXCLUDED.check_passed, evidence = EXCLUDED.evidence,
        created_at = EXCLUDED.created_at;

    IF o.agent_assessment IS NULL THEN
        DELETE FROM attribution_verdicts WHERE retrieval_id = o.retrieval_id
            AND attribution_model = 'self_report' AND model_version = 'outcomes-v1';
        RETURN;
    END IF;
    INSERT INTO attribution_verdicts (
        retrieval_id, attribution_model, model_version, result, check_passed, used_for_credit,
        evidence, created_at
    ) VALUES (
        o.retrieval_id, 'self_report', 'outcomes-v1',
        CASE WHEN claim_passed THEN 'helpful' WHEN NOT claim_passed THEN 'harmful'
             ELSE 'unknown' END::verdict_result,
        claim_passed, false,
        jsonb_strip_nulls(jsonb_build_object('agent_outcome', claimed)),
        o.created_at
    ) ON CONFLICT (retrieval_id, attribution_model, model_version) DO UPDATE SET
        result = EXCLUDED.result, check_passed = EXCLUDED.check_passed,
        evidence = EXCLUDED.evidence, created_at = EXCLUDED.created_at;
END;
$$;

SELECT write_outcome_verdicts(o) FROM outcomes o
WHERE o.evidence->>'outcome_source' IS DISTINCT FROM 'hook';

-- 2. Survival (H) and replay (D) are in the first-version setup, so they are credited. The
-- held-out trigger (0037) still keeps any verdict on a held-out retrieval uncredited.
UPDATE attribution_verdicts SET used_for_credit = true
WHERE attribution_model IN ('survival', 'replay') AND NOT used_for_credit;

-- 3. One credited verdict per retrieval, layered:
--   A plus B: the decided event-rule verdict, unless the diff check found none of the fix in
--     the work; otherwise the diff check's (as in 0038).
--   D settles: a decided replay verdict replaces both. Replay runs on a sample: disputed,
--     high-impact and possibly poisoned retrievals.
--   H later upgrades or downgrades a credit: when the result so far is helpful or harmful, a
--     decided survival verdict replaces it (landed: helpful; reverted: harmful). It never
--     credits a retrieval the layers below left ignored or unknown. The client posts it, so it
--     never overrides a decided replay (D is the server's own), and it never counts on a
--     retrieval by the entry's own author, who could otherwise post "landed" for credit.
CREATE OR REPLACE VIEW credited_verdicts AS
    WITH settled AS (
        SELECT DISTINCT ON (v.retrieval_id) v.*
        FROM counted_attribution_verdicts v
        LEFT JOIN attribution_verdicts b ON b.retrieval_id = v.retrieval_id
            AND b.attribution_model = 'diff_check' AND b.model_version = 'outcomes-v1'
        WHERE v.used_for_credit AND v.attribution_model <> 'survival'
        ORDER BY v.retrieval_id,
            (v.attribution_model = 'replay' AND v.result <> 'unknown') DESC,
            (v.attribution_model = 'event_rule' AND v.result <> 'unknown'
                AND b.diff_match IS DISTINCT FROM 0) DESC,
            (v.attribution_model = 'diff_check') DESC,
            v.created_at DESC
    )
    SELECT DISTINCT ON (c.retrieval_id) c.* FROM (
        SELECT * FROM settled
        UNION ALL
        SELECT h.* FROM counted_attribution_verdicts h
        JOIN settled s ON s.retrieval_id = h.retrieval_id
        JOIN retrievals r ON r.id = h.retrieval_id
        JOIN entries e ON e.id = r.entry_id
        WHERE h.attribution_model = 'survival' AND h.used_for_credit
            AND h.result IN ('helpful', 'harmful') AND s.result IN ('helpful', 'harmful')
            AND s.attribution_model <> 'replay' AND r.reporter_id <> e.created_by
    ) c
    ORDER BY c.retrieval_id, (c.attribution_model = 'survival') DESC, c.created_at DESC;
