-- Cue embedding at injection time (training export reads it instead of rebuilding cues from transcripts)
-- and the side-by-side log of heuristic and model outputs from the models sidecar.
-- Applied by: python3 scripts/db.py migrate (forward-only, one transaction per file).

ALTER TABLE injections ADD COLUMN cue_embedding vector(384);

CREATE TABLE sidecar_log (
    id        bigserial PRIMARY KEY,
    at        timestamptz NOT NULL DEFAULT now(),
    endpoint  text NOT NULL,
    session   text,
    heuristic jsonb NOT NULL,
    model     jsonb,
    served    text NOT NULL CHECK (served IN ('heuristic', 'model', 'fallback')),
    flag      boolean NOT NULL,
    ms        real NOT NULL
);
CREATE INDEX sidecar_log_at ON sidecar_log (at);
