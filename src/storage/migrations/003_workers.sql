CREATE TABLE pg_worker_heartbeats (
    id uuid PRIMARY KEY,
    expires_at timestamptz NOT NULL,
    paused_until timestamptz NOT NULL
);
