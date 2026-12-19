CREATE TABLE team_requests (
    owner_id bigint PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES sources ON DELETE CASCADE,
    revision bigint NOT NULL,
    request_id integer NOT NULL,
    reviewer boolean NOT NULL,
    token text UNIQUE NOT NULL,
    stage text NOT NULL CHECK (stage IN ('pick','link','consent','ready')),
    candidate bigint,
    expires_at timestamptz NOT NULL
);
