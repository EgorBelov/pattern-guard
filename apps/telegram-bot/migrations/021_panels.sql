CREATE TABLE moderator_panels (
    user_id bigint PRIMARY KEY REFERENCES recipients ON DELETE CASCADE,
    message_id bigint NOT NULL,
    revision text NOT NULL,
    actions jsonb NOT NULL DEFAULT '[]',
    page_after bigint NOT NULL DEFAULT 0,
    channel bigint,
    visible bigint[] NOT NULL DEFAULT '{}',
    expires_at timestamptz,
    check_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX panel_expiry ON moderator_panels(check_at) WHERE expires_at IS NOT NULL;
ALTER TABLE notifications ADD COLUMN in_panel boolean NOT NULL DEFAULT false;
