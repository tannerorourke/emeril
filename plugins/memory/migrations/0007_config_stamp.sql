-- The configuration stamp: one row per distinct recall configuration (profile scoring keys, reranker name,
-- package source digest), and the hash of the one each injection was written under.
-- Earlier rows keep a null config; there is no backfill.
-- Applied by: python3 scripts/db.py migrate (forward-only, one transaction per file).

CREATE TABLE configs (
    hash       text PRIMARY KEY,
    body       jsonb NOT NULL,
    first_seen timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE injections ADD COLUMN config text REFERENCES configs (hash);
