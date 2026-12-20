-- Learned matcher (MIT-946, domain/matcher.py): a recovery whose failing and passing runs only
-- the classifier matched (an agent rewrote the command between attempts) is matched_by
-- 'classifier' and records the matcher version that matched it; other rows leave it null.
ALTER TYPE recovery_match ADD VALUE IF NOT EXISTS 'classifier';
ALTER TABLE recoveries ADD COLUMN matcher_version integer;

-- counted_recoveries is SELECT *, which froze its columns in 0025; show the new one too.
CREATE OR REPLACE VIEW counted_recoveries AS SELECT * FROM recoveries WHERE NOT excluded;
