-- Correction entries (Zach's note, sections 7 and 15; MIT-1030): "the docs for X say this,
-- but in version Y you actually need that". What the documentation says that the fix
-- contradicts, in one sentence; NULL on every other entry. The version is the environment's.
ALTER TABLE entries ADD COLUMN docs_say text;
