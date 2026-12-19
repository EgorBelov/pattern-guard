-- Only the digest of an unclaimed invitation is stored. The numeric ID is
-- safe to use when revoking access without exposing the bearer credential.
CREATE TABLE registration_invites (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    digest bytea UNIQUE CHECK (octet_length(digest)=32),
    expires_at timestamptz NOT NULL,
    claimed_by bigint UNIQUE CHECK (claimed_by>0),
    CHECK ((digest IS NULL) = (claimed_by IS NOT NULL))
);
CREATE INDEX sources_owner_registered ON sources(owner_id) WHERE state <> 'disconnected';

-- Joining an independent review team prevents opening the moderation UI.
-- A self-registered owner must not be able to impose this role on strangers.
CREATE TABLE reviewer_consents (
    user_id bigint PRIMARY KEY CHECK (user_id>0),
    primary_chat_id bigint NOT NULL CHECK (primary_chat_id<0),
    expires_at timestamptz NOT NULL
);
