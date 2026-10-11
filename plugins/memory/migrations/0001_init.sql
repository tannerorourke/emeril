-- Initial memory schema: nine stores plus the migration ledger.
-- Applied by: python3 scripts/db.py migrate (forward-only, one transaction per file).

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE schema_migrations (
    name       text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

-- -- typed memory records; body holds the full validated record
CREATE TABLE records (
    id                text PRIMARY KEY,
    schema_version    integer NOT NULL,
    store             text NOT NULL CHECK (store IN ('episodic', 'semantic', 'procedural', 'implicit')),
    project           text,
    lifecycle         text NOT NULL CHECK (lifecycle IN
                        ('durable_fact', 'temporal_fact', 'open_intention', 'bounded_directive', 'trigger_event')),
    resolution        text CHECK (resolution IN ('open', 'done', 'abandoned', 'superseded', 'missed')),
    status            text NOT NULL CHECK (status IN ('active', 'historical', 'archived')),
    maturity          double precision NOT NULL CHECK (maturity BETWEEN 0 AND 1),
    activation_value  double precision NOT NULL CHECK (activation_value >= 0),
    activation_at     timestamptz NOT NULL,
    access_memory     integer NOT NULL DEFAULT 0,
    access_total      integer NOT NULL DEFAULT 0,
    access_last       timestamptz,
    injection_count   integer NOT NULL DEFAULT 0,
    injection_utilized integer NOT NULL DEFAULT 0,
    injection_harmful integer NOT NULL DEFAULT 0,
    valid_from        timestamptz NOT NULL,
    valid_until       timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    body              jsonb NOT NULL
);
CREATE INDEX records_status_lifecycle ON records (status, lifecycle);
CREATE INDEX records_project ON records (project);
CREATE INDEX records_open ON records (lifecycle) WHERE resolution = 'open';

-- -- corpus passages; content is null for sensitive paths
CREATE TABLE chunks (
    id         bigserial PRIMARY KEY,
    path       text NOT NULL,
    path_class text NOT NULL,
    chunk_idx  integer NOT NULL DEFAULT 0,
    content    text,
    passage    text NOT NULL,
    embedding  vector(384) NOT NULL,
    tsv        tsvector GENERATED ALWAYS AS (to_tsvector('english', passage)) STORED,
    model_id   text NOT NULL,
    hash       text NOT NULL,
    UNIQUE (path, chunk_idx)
);
CREATE INDEX chunks_embedding ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX chunks_tsv ON chunks USING gin (tsv);
CREATE INDEX chunks_path ON chunks (path);

CREATE TABLE edges (
    src    text NOT NULL,
    dst    text NOT NULL,
    kind   text NOT NULL CHECK (kind IN ('mentions', 'derived_from', 'succeeds', 'project', 'file')),
    weight double precision NOT NULL DEFAULT 1.0,
    PRIMARY KEY (src, dst, kind)
);
CREATE INDEX edges_dst ON edges (dst, kind);

CREATE TABLE episodes (
    session_id     text PRIMARY KEY,
    schema_version integer NOT NULL DEFAULT 1,
    host           text,
    project        text,
    started        timestamptz,
    ended          timestamptz,
    summary        text,
    trace          jsonb,
    hash           text
);

CREATE TABLE sessions (
    id             text PRIMARY KEY,
    schema_version integer NOT NULL DEFAULT 1,
    host           text NOT NULL,
    project        text,
    started        timestamptz NOT NULL DEFAULT now(),
    last_seen      timestamptz NOT NULL DEFAULT now(),
    summary_due    timestamptz,
    closed         timestamptz,
    summary        text
);
CREATE INDEX sessions_open ON sessions (last_seen) WHERE closed IS NULL;

CREATE TABLE injections (
    id          bigserial PRIMARY KEY,
    record_id   text NOT NULL,
    session     text NOT NULL,
    cue_hash    text,
    label       text CHECK (label IN ('utilized', 'inert', 'contaminating', 'intrusive', 'obstructive')),
    injected_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX injections_session ON injections (session, injected_at);
CREATE INDEX injections_record ON injections (record_id);
CREATE INDEX injections_unlabelled ON injections (injected_at) WHERE label IS NULL;

CREATE TABLE suppressions (
    session    text NOT NULL,
    record_id  text NOT NULL,
    mode       text NOT NULL CHECK (mode IN ('intrusive', 'obstructive')),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (session, record_id)
);

CREATE TABLE priors (
    name       text NOT NULL,
    version    integer NOT NULL,
    value      jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (name, version)
);

CREATE TABLE provenance (
    class     text NOT NULL CHECK (class IN ('corpus', 'episode', 'ledger', 'trace')),
    source    text NOT NULL,
    hash      text NOT NULL,
    last_seen timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (class, source)
);
