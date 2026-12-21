-- The agent reviewer's prompt and rubric (note section 15, MIT-1028): its version is a
-- `review` prompt version, recorded on the agent review it produced, with the share of rubric
-- items it answered yes (note section 17: "reviewer prompt version, verdict, score").
ALTER TYPE prompt_kind ADD VALUE 'review';
ALTER TABLE reviews ADD COLUMN score double precision CHECK (score BETWEEN 0 AND 1);
