-- NULL message_id: first send pending. Persist Telegram backoff across restarts.
ALTER TABLE stream_views ALTER COLUMN message_id DROP NOT NULL,
    ADD COLUMN next_at timestamptz NOT NULL DEFAULT now(),
    ADD COLUMN token uuid NOT NULL DEFAULT gen_random_uuid();
CREATE INDEX stream_recent ON messages(received_at DESC,chat_id,message_id,version DESC)
    WHERE link_status IN ('post','linked');
