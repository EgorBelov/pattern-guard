ALTER TABLE pg_rule_versions
    ADD COLUMN request_id uuid,
    ADD COLUMN request_hash text,
    ADD CHECK ((request_id IS NULL) = (request_hash IS NULL)),
    ADD UNIQUE (tenant_id, integration_id, source_key, request_id);
