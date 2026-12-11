-- Only a digest of the external ID and the version floor survive deletion.
CREATE TABLE pg_expired_versions (
    tenant_id text NOT NULL,
    integration_id text NOT NULL,
    message_hash bytea NOT NULL,
    version integer NOT NULL,
    PRIMARY KEY (tenant_id, integration_id, message_hash)
);
CREATE INDEX pg_receipt_job ON pg_event_receipts(job_id);
CREATE INDEX pg_cache_age ON pg_signal_cache(created_at);
CREATE INDEX pg_analytics_age ON pg_classifications(recorded_at);
