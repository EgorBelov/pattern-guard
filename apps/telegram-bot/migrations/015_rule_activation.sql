ALTER TABLE rule_drafts ADD COLUMN prompt_id bigint;
CREATE UNIQUE INDEX rule_input ON rule_drafts(owner_id,prompt_id) WHERE prompt_id IS NOT NULL;
CREATE INDEX rule_expiry ON rule_drafts(expires_at);

-- Creation in the API is not activation. Record the latter with the bot's revision change.
CREATE TABLE rule_activations (
    source_id bigint NOT NULL REFERENCES sources(source_id),
    revision bigint NOT NULL,
    profile_id text NOT NULL,
    version_id uuid,
    restored_from uuid,
    activated_at timestamptz,
    PRIMARY KEY (source_id, revision)
);
INSERT INTO rule_activations(source_id,revision,profile_id,version_id)
    SELECT source_id,revision,profile_id,profile_version_id FROM sources WHERE profile_version_id IS NOT NULL;
CREATE INDEX activated_version ON rule_activations(source_id, version_id);
