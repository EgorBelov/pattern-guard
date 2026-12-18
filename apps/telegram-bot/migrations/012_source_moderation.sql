CREATE OR REPLACE VIEW case_details AS
SELECT c.id, c.status, c.decision, s.id AS submission_id, s.result, s.context_snapshot,
       m.chat_id, m.message_id, m.version, m.kind, m.body, m.tg_date, m.expires_at,
       p.channel_id, p.channel_title, p.group_title, p.moderators, p.state, p.notify,
       (h.version=m.version AND s.status IN ('completed','needs_review') AND c.status='open'
        AND m.link_status IN ('post','linked','chat') AND m.skip_reason IS NULL) AS current_version,
       p.source_id, m.message_thread_id, coalesce(p.channel_id,p.chat_id) AS primary_id,
       p.source_kind, p.chat_type
FROM review_cases c JOIN submissions s ON s.id=c.submission_id
JOIN messages m USING(chat_id,message_id,version)
JOIN message_heads h USING(chat_id,message_id)
JOIN source_chats b ON b.chat_id=m.chat_id
JOIN sources p ON p.source_id=b.source_id
WHERE (m.kind='post' AND b.role='channel') OR (m.kind='comment' AND b.role='discussion')
   OR (m.kind='chat_message' AND b.role IN ('discussion','chat'));

CREATE OR REPLACE VIEW moderation_targets AS
SELECT t.*, 'comment'::text AS kind, p.discussion_chat_id, p.moderators AS allowed,
       p.source_id, p.source_kind, p.chat_type
FROM delete_targets t JOIN sources p USING(channel_id) WHERE p.delete_comments
UNION ALL
SELECT d.id,d.channel_id,d.chat_id,d.message_id,d.version,d.tg_date,d.expires_at,s.job_id,
       p.revision,c.decided_by,d.status,d.decision,m.kind,p.discussion_chat_id,p.moderators,
       p.source_id,p.source_kind,p.chat_type
FROM case_details d JOIN review_cases c ON c.id=d.id JOIN submissions s ON s.id=d.submission_id
JOIN messages m ON (m.chat_id,m.message_id,m.version)=(d.chat_id,d.message_id,d.version)
JOIN message_heads h ON (h.chat_id,h.message_id,h.version)=(m.chat_id,m.message_id,m.version)
JOIN sources p ON p.source_id=d.source_id
WHERE EXISTS (SELECT 1 FROM polling_state WHERE delete_after IS NULL OR m.tg_date>delete_after)
  AND p.state='active' AND m.root_message_id IS NULL AND m.skip_reason IS NULL
  AND ((m.kind='post' AND m.link_status='post' AND p.channel_id=m.chat_id AND p.moderate_posts AND p.delete_posts)
    OR (m.kind='chat_message' AND m.link_status='chat' AND m.chat_id=coalesce(p.chat_id,p.discussion_chat_id)
        AND p.moderate_chat AND p.delete_chat
        AND NOT EXISTS (SELECT 1 FROM discussion_roots x WHERE x.discussion_chat_id=m.chat_id
                        AND x.root_message_id=m.message_id)))
  AND s.status='completed' AND s.result->'verdict'->>'schema_version' IN ('5','7','8')
  AND s.result->'verdict'->>'recommendation'='review';

CREATE INDEX recent_chat_messages ON messages(chat_id,received_at DESC) WHERE link_status='chat';
