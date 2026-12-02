CREATE TABLE IF NOT EXISTS pg_message_versions (
    id uuid PRIMARY KEY,
    tenant_id text NOT NULL,
    integration_id text NOT NULL,
    message_id text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    payload jsonb NOT NULL,
    UNIQUE (tenant_id, integration_id, message_id, version)
);

CREATE TABLE IF NOT EXISTS pg_jobs (
    id uuid PRIMARY KEY,
    message_version_id uuid NOT NULL UNIQUE REFERENCES pg_message_versions(id),
    queue text NOT NULL CHECK (queue IN ('live', 'audit')),
    status text NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'completed', 'needs_review', 'failed')),
    attempts integer NOT NULL DEFAULT 0,
    available_at timestamptz NOT NULL DEFAULT now(),
    lease_until timestamptz,
    verdict jsonb,
    error text,
    CHECK ((status = 'running') = (lease_until IS NOT NULL)),
    CHECK ((status = 'completed') = (verdict IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS pg_jobs_ready
    ON pg_jobs (queue, available_at, id) WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS pg_jobs_leased
    ON pg_jobs (lease_until) WHERE status = 'running';

CREATE TABLE IF NOT EXISTS pg_event_receipts (
    tenant_id text NOT NULL,
    integration_id text NOT NULL,
    event_id text NOT NULL,
    job_id uuid NOT NULL REFERENCES pg_jobs(id),
    PRIMARY KEY (tenant_id, integration_id, event_id)
);

CREATE TABLE IF NOT EXISTS pg_signal_cache (
    key text PRIMARY KEY,
    signals jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
