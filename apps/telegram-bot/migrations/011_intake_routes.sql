-- Old pending replies were collected for comments only, never for chat moderation.
ALTER TABLE messages ADD COLUMN pending_chat_allowed boolean NOT NULL DEFAULT false;

CREATE INDEX chat_history ON messages(chat_id) WHERE kind='chat_message';

CREATE VIEW intake_routes AS
SELECT channel_id AS chat_id, 'post' AS kind, moderate_posts AS enabled
FROM sources WHERE state='active' AND channel_id IS NOT NULL
UNION ALL
SELECT discussion_chat_id, 'comment', moderate_comments
FROM sources WHERE state='active' AND discussion_chat_id IS NOT NULL
UNION ALL
SELECT coalesce(chat_id,discussion_chat_id), 'chat_message', moderate_chat
FROM sources WHERE state='active' AND source_kind IN ('pair','chat');
