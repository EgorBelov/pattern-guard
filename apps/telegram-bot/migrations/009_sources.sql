ALTER TABLE connections RENAME TO sources;
ALTER TABLE sources DROP CONSTRAINT connections_pkey;
ALTER TABLE sources
    ALTER COLUMN channel_id DROP NOT NULL,
    ALTER COLUMN discussion_chat_id DROP NOT NULL,
    ADD COLUMN source_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ADD COLUMN source_kind text NOT NULL DEFAULT 'pair',
    ADD COLUMN chat_id bigint UNIQUE CHECK (chat_id < 0),
    ADD COLUMN chat_type text CHECK (chat_type IN ('group','supergroup','forum')),
    ADD COLUMN moderate_chat boolean NOT NULL DEFAULT false,
    ADD COLUMN delete_chat boolean NOT NULL DEFAULT false,
    ADD UNIQUE (channel_id),
    ADD CONSTRAINT source_shape CHECK (
        (source_kind='pair' AND channel_id IS NOT NULL AND discussion_chat_id IS NOT NULL
            AND chat_id IS NULL AND chat_type IS NULL)
        OR (source_kind='channel' AND channel_id IS NOT NULL AND discussion_chat_id IS NULL
            AND chat_id IS NULL AND chat_type IS NULL AND NOT moderate_comments AND NOT delete_comments
            AND NOT moderate_chat AND NOT delete_chat)
        OR (source_kind='chat' AND channel_id IS NULL AND discussion_chat_id IS NULL
            AND chat_id IS NOT NULL AND chat_type IS NOT NULL AND NOT moderate_posts AND NOT delete_posts
            AND NOT moderate_comments AND NOT delete_comments)
    ),
    ADD CHECK (state <> 'legacy' OR source_kind='pair');

-- A chat is reserved across all roles, including while paused or disconnected.
-- Separate UNIQUE indexes on channel_id and discussion_chat_id cannot enforce this.
ALTER TABLE sources ADD CONSTRAINT unique_source_chat EXCLUDE USING gist (
    int8multirange(
        int8range(coalesce(channel_id,chat_id),coalesce(channel_id,chat_id),'[]'),
        CASE WHEN discussion_chat_id IS NULL THEN 'empty'::int8range
             ELSE int8range(discussion_chat_id,discussion_chat_id,'[]') END
    ) WITH &&
);

CREATE VIEW source_chats AS
    SELECT source_id,channel_id AS chat_id,'channel' AS role FROM sources WHERE channel_id IS NOT NULL
    UNION ALL
    SELECT source_id,discussion_chat_id,'discussion' FROM sources WHERE discussion_chat_id IS NOT NULL
    UNION ALL
    SELECT source_id,chat_id,'chat' FROM sources WHERE chat_id IS NOT NULL;

-- Message history and old callback buttons are keyed by Telegram chat IDs.
CREATE FUNCTION guard_source_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' OR (OLD.source_id,OLD.channel_id,OLD.discussion_chat_id,OLD.chat_id)
        IS DISTINCT FROM (NEW.source_id,NEW.channel_id,NEW.discussion_chat_id,NEW.chat_id)
        OR (OLD.owner_id IS NOT NULL AND OLD.owner_id IS DISTINCT FROM NEW.owner_id) THEN
        RAISE EXCEPTION 'source_identity_reserved' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER preserve_source_identity BEFORE UPDATE OR DELETE ON sources
    FOR EACH ROW EXECUTE FUNCTION guard_source_identity();

-- Until onboarding and rights support new types, pair-only paths must fail closed.
CREATE VIEW connections AS SELECT * FROM sources WHERE source_kind='pair' WITH CHECK OPTION;

ALTER TABLE messages DROP CONSTRAINT messages_kind_check, DROP CONSTRAINT messages_link_status_check,
    ADD COLUMN message_thread_id bigint CHECK (message_thread_id > 0),
    ADD CONSTRAINT message_kind_link CHECK (
        (kind='post' AND link_status='post') OR
        (kind='comment' AND link_status IN ('pending_link','linked','unlinked')) OR
        (kind='chat_message' AND link_status='chat' AND root_message_id IS NULL)
    ),
    ADD CHECK (message_thread_id IS NULL OR kind='chat_message');

CREATE OR REPLACE VIEW case_details AS
SELECT c.id, c.status, c.decision, s.id AS submission_id, s.result, s.context_snapshot,
       m.chat_id, m.message_id, m.version, m.kind, m.body, m.tg_date, m.expires_at,
       p.channel_id, p.channel_title, p.group_title, p.moderators, p.state, p.notify,
       (h.version=m.version AND s.status IN ('completed','needs_review') AND c.status='open'
        AND m.link_status IN ('post','linked')) AS current_version,
       p.source_id, m.message_thread_id
FROM review_cases c JOIN submissions s ON s.id=c.submission_id
JOIN messages m USING(chat_id,message_id,version)
JOIN message_heads h USING(chat_id,message_id)
JOIN connections p ON (m.kind='post' AND m.chat_id=p.channel_id)
                   OR (m.kind='comment' AND m.chat_id=p.discussion_chat_id);
