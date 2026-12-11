-- Historical timestamps cannot be reconstructed from available_at (it changes on retry).
ALTER TABLE pg_jobs
    ADD COLUMN created_at timestamptz,
    ADD COLUMN started_at timestamptz,
    ADD COLUMN finished_at timestamptz,
    ADD COLUMN updated_at timestamptz;
ALTER TABLE pg_jobs
    ALTER COLUMN created_at SET DEFAULT statement_timestamp(),
    ALTER COLUMN updated_at SET DEFAULT statement_timestamp();

CREATE INDEX pg_jobs_finished ON pg_jobs (finished_at) WHERE finished_at IS NOT NULL;
