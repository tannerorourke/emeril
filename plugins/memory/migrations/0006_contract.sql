-- The instruction contract's columns: whose statement a source is, the source file's modified time,
-- the contract and render form an injection was served under, and the two suppress modes that close a record.
-- asserted_by is backfilled from the source class: ledger user; corpus auto_memory: assistant, other corpus
-- document; episode assistant; trace tool. Record bodies take the same value.
-- Applied by: python3 scripts/db.py migrate (forward-only, one transaction per file).

ALTER TABLE provenance
    ADD COLUMN asserted_by text,
    ADD COLUMN modified_at timestamptz;

UPDATE provenance SET asserted_by = CASE
    WHEN class = 'ledger' THEN 'user'
    WHEN class = 'corpus' AND source LIKE 'auto\_memory:%' THEN 'assistant'
    WHEN class = 'corpus' THEN 'document'
    WHEN class = 'episode' THEN 'assistant'
    ELSE 'tool'
END;

ALTER TABLE provenance
    ALTER COLUMN asserted_by SET NOT NULL,
    ADD CONSTRAINT provenance_asserted_by_check CHECK (asserted_by IN ('user', 'assistant', 'document', 'tool'));

UPDATE records SET body = jsonb_set(body, '{provenance,asserted_by}', to_jsonb(CASE
        WHEN body->'provenance'->>'class' = 'ledger' THEN 'user'
        WHEN body->'provenance'->>'class' = 'corpus' AND body->'provenance'->>'source' LIKE 'auto\_memory:%' THEN 'assistant'
        WHEN body->'provenance'->>'class' = 'corpus' THEN 'document'
        WHEN body->'provenance'->>'class' = 'episode' THEN 'assistant'
        ELSE 'tool'
    END::text))
WHERE NOT (body->'provenance' ? 'asserted_by');

ALTER TABLE injections
    ADD COLUMN contract_version text NOT NULL DEFAULT 'c0',
    ADD COLUMN render_body      text NOT NULL DEFAULT 'chunk';

ALTER TABLE suppressions DROP CONSTRAINT suppressions_mode_check;
ALTER TABLE suppressions ADD CONSTRAINT suppressions_mode_check
    CHECK (mode IN ('intrusive', 'obstructive', 'outdated', 'wrong'));

ALTER TABLE injections DROP CONSTRAINT injections_label_check;
ALTER TABLE injections ADD CONSTRAINT injections_label_check
    CHECK (label IN ('utilized', 'inert', 'contaminating', 'intrusive', 'obstructive', 'outdated', 'wrong'));
