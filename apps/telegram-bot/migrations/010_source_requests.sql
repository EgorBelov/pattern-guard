ALTER TABLE connection_requests
    DROP CONSTRAINT connection_requests_check,
    ADD COLUMN pick_chat boolean NOT NULL DEFAULT false,
    ADD COLUMN chat_id bigint CHECK (chat_id < 0),
    ADD COLUMN chat_type text CHECK (chat_type IN ('group','supergroup','forum')),
    ADD CONSTRAINT selection_shape CHECK (
        (profile_id IS NULL AND num_nonnulls(channel_id,discussion_chat_id,chat_id,chat_type)=0)
        OR (profile_id IS NOT NULL AND NOT pick_chat AND channel_id IS NOT NULL
            AND chat_id IS NULL AND chat_type IS NULL)
        OR (profile_id IS NOT NULL AND pick_chat AND channel_id IS NULL AND discussion_chat_id IS NULL
            AND chat_id IS NOT NULL AND chat_type IS NOT NULL)
    );

ALTER TABLE sources ADD COLUMN migrated_to bigint UNIQUE CHECK (
    migrated_to IS NULL OR (source_kind='chat' AND chat_type='group' AND migrated_to < 0
        AND migrated_to <> chat_id AND state='disconnected')
);

CREATE TABLE chat_consent_requests (
    source_id bigint PRIMARY KEY REFERENCES sources,
    revision bigint NOT NULL, owner_id bigint NOT NULL,
    token text NOT NULL, expires_at timestamptz NOT NULL
);
