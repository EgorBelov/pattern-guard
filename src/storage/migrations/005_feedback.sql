CREATE TABLE pg_feedback (
    tenant_id text NOT NULL,
    integration_id text NOT NULL,
    feedback_id text NOT NULL,
    job_id uuid NOT NULL REFERENCES pg_jobs(id) ON DELETE CASCADE,
    version integer NOT NULL,
    decision text NOT NULL,
    action_status text NOT NULL,
    reason text,
    source text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, integration_id, feedback_id)
);
CREATE INDEX pg_feedback_job ON pg_feedback(job_id);
