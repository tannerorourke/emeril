-- Session register and summary queue: the transcript path, the turn count last summarized, turn candidates.
-- Applied by: python3 scripts/db.py migrate (forward-only, one transaction per file).

ALTER TABLE sessions
    ADD COLUMN transcript_path text,
    ADD COLUMN summary_turns integer;
CREATE INDEX sessions_due ON sessions (summary_due) WHERE summary_due IS NOT NULL;

-- -- quick consolidation marks an injection whose record the reply overlaps; the nightly judge labels it
ALTER TABLE injections ADD COLUMN candidate boolean NOT NULL DEFAULT false;
