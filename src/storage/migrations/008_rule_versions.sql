CREATE TABLE pg_rule_versions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id text NOT NULL,
    integration_id text NOT NULL,
    profile_id text NOT NULL CHECK (length(profile_id) BETWEEN 1 AND 128),
    source_key uuid,
    version_no integer,
    previous_id uuid,
    author_ref text,
    document jsonb NOT NULL CHECK (jsonb_typeof(document) = 'object'),
    profile_digest text NOT NULL,
    registry_digest text NOT NULL,
    registry_version text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, integration_id, id),
    UNIQUE (tenant_id, integration_id, source_key, profile_id, id),
    UNIQUE (tenant_id, integration_id, source_key, version_no),
    FOREIGN KEY (tenant_id, integration_id, source_key, profile_id, previous_id)
        REFERENCES pg_rule_versions(tenant_id, integration_id, source_key, profile_id, id),
    CHECK (previous_id IS DISTINCT FROM id),
    CHECK ((source_key IS NULL AND version_no IS NULL AND previous_id IS NULL AND author_ref IS NULL)
        OR (source_key IS NOT NULL AND version_no IS NOT NULL AND version_no > 0
            AND author_ref IS NOT NULL AND length(btrim(author_ref)) BETWEEN 1 AND 128))
);

CREATE UNIQUE INDEX pg_template_snapshots ON pg_rule_versions
    (tenant_id, integration_id, profile_id, registry_digest, profile_digest) WHERE source_key IS NULL;

CREATE FUNCTION reject_rule_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'immutable rule version' USING ERRCODE = '23514';
END;
$$;
CREATE TRIGGER immutable_rules BEFORE UPDATE OR DELETE ON pg_rule_versions
    FOR EACH ROW EXECUTE FUNCTION reject_rule_change();

-- NULL is reserved for jobs registered before version pinning.
ALTER TABLE pg_message_versions ADD COLUMN rule_id uuid,
    ADD FOREIGN KEY (tenant_id, integration_id, rule_id) REFERENCES pg_rule_versions(tenant_id, integration_id, id);
