-- Stored recall inputs, so the prompt path only looks things up: a per-item prior written by the priors
-- refresh, record embeddings and text indexes, and the term document frequencies the lexical leg ranks by.
-- Applied by: python3 scripts/db.py migrate (forward-only, one transaction per file).

ALTER TABLE records
    ADD COLUMN prior       double precision,
    ADD COLUMN embedding   vector(384),
    ADD COLUMN embedded_at timestamptz,
    ADD COLUMN tsv         tsvector GENERATED ALWAYS AS (to_tsvector('english',
        coalesce(body->>'description', '') || ' ' || coalesce(body->>'summary', '') || ' '
        || coalesce(body->>'details', ''))) STORED;
CREATE INDEX records_embedding ON records USING hnsw (embedding vector_cosine_ops);
CREATE INDEX records_tsv ON records USING gin (tsv);

ALTER TABLE chunks ADD COLUMN prior double precision;

CREATE TABLE lexicon (
    lexeme text PRIMARY KEY,
    ndoc   integer NOT NULL
);
