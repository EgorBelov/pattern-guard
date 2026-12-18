-- One current screen per source. Replacing the token invalidates all older buttons.
CREATE TABLE rule_drafts (
    source_id bigint PRIMARY KEY REFERENCES sources(source_id),
    owner_id bigint NOT NULL,
    revision bigint NOT NULL,
    token uuid NOT NULL UNIQUE,
    expires_at timestamptz NOT NULL,
    draft jsonb NOT NULL CHECK (jsonb_typeof(draft) = 'object')
);
