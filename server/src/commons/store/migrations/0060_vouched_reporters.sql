-- An admin can vouch for a reporter (MIT-1016, decision 0028): a vouched reporter is TL2
-- without the approved-entry record, so their entries go live provisionally, still unreviewed.
-- A harmful rejection still drops them to TL0.
ALTER TABLE reporters ADD COLUMN vouched boolean NOT NULL DEFAULT false;
