-- One verdict per attribution model per retrieval (decision
-- 2026-12-19-MIT-957-layered-attribution). `outcomes` stays the credited summary; verdicts sit
-- beside it so several models can judge the same retrieval and be compared. Only verdicts with
-- `used_for_credit` feed ranking, through counted_attribution_verdicts.
CREATE TYPE attribution_model AS ENUM (
    'event_rule', 'diff_check', 'holdout', 'replay', 'verifiable_self_report', 'self_report',
    'llm_judge', 'survival'
);
CREATE TYPE verdict_result AS ENUM ('helpful', 'harmful', 'ignored', 'unknown');

CREATE TABLE attribution_verdicts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    retrieval_id uuid NOT NULL REFERENCES retrievals (id),
    attribution_model attribution_model NOT NULL,
    model_version text NOT NULL,  -- version of the attribution code, prompt or judge
    result verdict_result NOT NULL DEFAULT 'unknown',
    confidence double precision CHECK (confidence BETWEEN 0 AND 1),
    anchors_touched boolean,
    diff_match double precision CHECK (diff_match BETWEEN 0 AND 1),
    check_passed boolean,
    attempts_after integer CHECK (attempts_after >= 0),
    tokens_after bigint CHECK (tokens_after >= 0),
    survived_days integer CHECK (survived_days >= 0),
    used_for_credit boolean NOT NULL DEFAULT false,
    evidence jsonb NOT NULL DEFAULT '{}',
    UNIQUE (retrieval_id, attribution_model, model_version)
);
CREATE TRIGGER attribution_verdicts_set_updated_at BEFORE UPDATE ON attribution_verdicts
    FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- Exclusion follows the retrieval and its outcome (decision 0030): verdicts have no flag of
-- their own.
CREATE VIEW counted_attribution_verdicts AS
    SELECT v.* FROM attribution_verdicts v JOIN retrievals r ON r.id = v.retrieval_id
    WHERE NOT r.excluded AND NOT EXISTS (
        SELECT 1 FROM outcomes o WHERE o.retrieval_id = v.retrieval_id AND o.excluded
    );

-- The two verdicts an outcome row already holds. diff_check: `used` (decision 0036) as
-- diff_match, and the outcome as check_passed; credited, so ranking is what it was. Its
-- evidence says who set the outcome, since self-reported outcomes keep their reliability
-- discount. self_report: the agent's claimed outcome, never credited. Both mirror the outcome
-- row's created_at, which ranking's age decay reads.
CREATE FUNCTION write_outcome_verdicts(o outcomes) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    used_share double precision := CASE o.used
        WHEN 'yes' THEN 1 WHEN 'partial' THEN 0.5 WHEN 'no' THEN 0 END;
    passed boolean := CASE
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

-- Every write to an outcome (hooks, reports, corrections and their undo) rewrites its verdicts.
CREATE FUNCTION outcomes_write_verdicts() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM write_outcome_verdicts(NEW);
    RETURN NULL;
END;
$$;
CREATE TRIGGER outcomes_write_verdicts
    AFTER INSERT OR UPDATE OF retrieval_id, used, outcome, evidence, agent_assessment, created_at
    ON outcomes FOR EACH ROW EXECUTE FUNCTION outcomes_write_verdicts();

-- Backfill every existing outcome.
SELECT write_outcome_verdicts(o) FROM outcomes o;
