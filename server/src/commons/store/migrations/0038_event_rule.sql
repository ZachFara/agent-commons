-- Attribution model A, the event rule (MIT-959, decision 2026-12-20-MIT-959-event-rule). Stop
-- writes its verdicts into attribution_verdicts (0036) as `event_rule`, credited beside the
-- diff check. "A plus B" (design note section 16): the event rule decides helpful, harmful or
-- ignored, and the diff check confirms the entry was used. So a retrieval's credited verdict
-- is its decided event-rule verdict unless the diff check found none of the fix in the work;
-- otherwise the diff check's. One row per retrieval, so no reader counts a retrieval twice.
-- Ranking still reads only the diff check: moving the score is its own change (MIT-941).
CREATE VIEW credited_verdicts AS
    SELECT DISTINCT ON (v.retrieval_id) v.*
    FROM counted_attribution_verdicts v
    LEFT JOIN attribution_verdicts b ON b.retrieval_id = v.retrieval_id
        AND b.attribution_model = 'diff_check' AND b.model_version = 'outcomes-v1'
    WHERE v.used_for_credit
    ORDER BY v.retrieval_id,
        (v.attribution_model = 'event_rule' AND v.result <> 'unknown'
            AND b.diff_match IS DISTINCT FROM 0) DESC,
        (v.attribution_model = 'diff_check') DESC,
        v.created_at DESC;
