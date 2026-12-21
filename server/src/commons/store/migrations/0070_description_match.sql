-- The agent's stated intent as its own matching step (MIT-1031, design note section 8 step 4):
-- a command joined to a failing check because the agent gave both the same Bash description
-- is matched_by 'description', more reliable than the classifier and less than the exact keys.
ALTER TYPE recovery_match ADD VALUE IF NOT EXISTS 'description' BEFORE 'classifier';
