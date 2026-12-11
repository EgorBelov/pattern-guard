-- Keep attempts monotonic: workers use it to fence late results.
ALTER TABLE pg_jobs ADD COLUMN retry_base integer NOT NULL DEFAULT 0;

CREATE TABLE pg_job_attempts (
    job_id uuid NOT NULL REFERENCES pg_jobs(id) ON DELETE CASCADE,
    attempt integer NOT NULL,
    outcome text NOT NULL,
    error text,
    ended_at timestamptz,
    PRIMARY KEY (job_id, attempt)
);

CREATE FUNCTION record_job_attempt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'running' THEN
        INSERT INTO pg_job_attempts VALUES (
            OLD.id, OLD.attempts,
            CASE WHEN NEW.status = 'running' THEN 'expired' ELSE NEW.status END,
            CASE WHEN NEW.status = 'running' THEN 'lease_expired' ELSE NEW.error END,
            NEW.updated_at
        );
    ELSIF OLD.status = 'failed' AND NEW.status = 'queued' THEN
        -- Preserve failures that predate this migration.
        INSERT INTO pg_job_attempts VALUES (OLD.id, OLD.attempts, 'failed', OLD.error, OLD.finished_at)
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER job_attempt_history AFTER UPDATE OF status ON pg_jobs
FOR EACH ROW EXECUTE FUNCTION record_job_attempt();
