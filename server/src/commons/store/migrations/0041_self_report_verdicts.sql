-- Attribution model E, the verifiable self-report (decision
-- 2026-12-20-MIT-962-self-report-and-judge). `report` may carry `applied: {entry_id,
-- quoted_change}`, stored in the outcome's evidence; the Stop hook adds `applied.matched`, the
-- share of the quote's lines it saw the agent write or run after the retrieval. Never credited.
--
-- verified: the claim names this retrieval's entry and every quoted line was seen.
-- check_passed: the outcome, only when a hook observed it; the agent's word is not a check.
-- result: helpful or harmful only when verified and the check decided; otherwise unknown.
CREATE FUNCTION write_self_report_check(o outcomes) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    claim jsonb := o.evidence->'applied';
    matched double precision := (claim->>'matched')::double precision;
    passed boolean := CASE
        WHEN o.evidence->>'outcome_source' IS DISTINCT FROM 'hook' THEN NULL
        WHEN o.outcome IN ('tests_passed', 'error_resolved', 'user_accepted') THEN true
        WHEN o.outcome IN ('tests_failed', 'error_persisted', 'user_rejected') THEN false END;
    same_entry boolean;
    verified boolean;
BEGIN
    IF claim IS NULL THEN
        DELETE FROM attribution_verdicts WHERE retrieval_id = o.retrieval_id
            AND attribution_model = 'verifiable_self_report' AND model_version = 'quote-v1';
        RETURN;
    END IF;
    SELECT r.entry_id::text = claim->>'entry_id' INTO same_entry
        FROM retrievals r WHERE r.id = o.retrieval_id;
    verified := coalesce(same_entry AND matched = 1, false);
    INSERT INTO attribution_verdicts (
        retrieval_id, attribution_model, model_version, result, check_passed, used_for_credit,
        evidence, created_at
    ) VALUES (
        o.retrieval_id, 'verifiable_self_report', 'quote-v1',
        CASE WHEN verified AND passed THEN 'helpful' WHEN verified AND NOT passed THEN 'harmful'
             ELSE 'unknown' END::verdict_result,
        passed, false,
        jsonb_strip_nulls(jsonb_build_object(
            'verified', verified, 'same_entry', same_entry, 'quote_match', matched
        )),
        o.created_at
    ) ON CONFLICT (retrieval_id, attribution_model, model_version) DO UPDATE SET
        result = EXCLUDED.result, check_passed = EXCLUDED.check_passed,
        evidence = EXCLUDED.evidence, created_at = EXCLUDED.created_at;
END;
$$;

CREATE FUNCTION outcomes_write_self_report_check() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM write_self_report_check(NEW);
    RETURN NULL;
END;
$$;
CREATE TRIGGER outcomes_write_self_report_check
    AFTER INSERT OR UPDATE OF retrieval_id, outcome, evidence, created_at
    ON outcomes FOR EACH ROW EXECUTE FUNCTION outcomes_write_self_report_check();

-- Attribution model G, the LLM judge: its prompt is a text surface, versioned like the others.
-- The `judge` prompt_kind value comes from 0046_prompt_kinds.sql (MIT-967), not from here.
