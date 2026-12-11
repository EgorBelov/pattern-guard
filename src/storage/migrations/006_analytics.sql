CREATE TABLE pg_classifications (
    recorded_at timestamptz NOT NULL DEFAULT now(),
    tenant_id text NOT NULL,
    integration_id text NOT NULL,
    source text NOT NULL,
    profile_id text NOT NULL,
    outcome text NOT NULL,
    cache_hit boolean NOT NULL,
    local_rule boolean NOT NULL,
    signals text[] NOT NULL,
    calls jsonb NOT NULL
);
CREATE INDEX pg_classifications_period ON pg_classifications(tenant_id,integration_id,recorded_at);
