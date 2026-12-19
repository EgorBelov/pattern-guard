ALTER TABLE recipients
    ADD COLUMN notice_mode text NOT NULL DEFAULT 'digest' CHECK (notice_mode IN ('digest','quiet','each')),
    ADD COLUMN digest_mid bigint,
    ADD COLUMN digest_count bigint NOT NULL DEFAULT 0,
    ADD COLUMN digest_due timestamptz NOT NULL DEFAULT '-infinity',
    ADD COLUMN send_after timestamptz NOT NULL DEFAULT '-infinity',
    ADD COLUMN digest_seen bigint NOT NULL DEFAULT 0,
    ADD COLUMN digest_high bigint NOT NULL DEFAULT 0,
    ADD COLUMN digest_remind boolean NOT NULL DEFAULT false;
CREATE INDEX notification_inbox ON notifications(moderator_id,case_id) WHERE delivery_status='pending';
