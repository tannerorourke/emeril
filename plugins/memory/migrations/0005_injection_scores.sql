-- The scores an injection was selected on, and the path that served it: push (recall on the prompt) or pull.
-- A carried activation-set row was not scored, so both scores stay null; rerank_score is null with rerank off.
-- Applied by: python3 scripts/db.py migrate (forward-only, one transaction per file).

ALTER TABLE injections
    ADD COLUMN path         text NOT NULL DEFAULT 'push' CHECK (path IN ('push', 'pull')),
    ADD COLUMN hybrid_score double precision,
    ADD COLUMN rerank_score double precision;
