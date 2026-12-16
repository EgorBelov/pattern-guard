ALTER TABLE connections ADD COLUMN delete_posts boolean NOT NULL DEFAULT false,
                        ADD COLUMN delete_comments boolean NOT NULL DEFAULT false,
                        ADD COLUMN post_deleters bigint[] NOT NULL DEFAULT '{}',
                        ADD CONSTRAINT post_deleters_are_moderators CHECK (post_deleters <@ moderators);
ALTER TABLE notifications ADD COLUMN confirm_token text,
                          ADD COLUMN confirm_until timestamptz,
                          ADD COLUMN offered_revision bigint,
                          ADD CONSTRAINT confirmation_complete CHECK ((confirm_token IS NULL) = (confirm_until IS NULL));
CREATE INDEX confirmation_due ON notifications(confirm_until) WHERE confirm_until IS NOT NULL;

CREATE VIEW moderation_targets AS
SELECT t.*, 'comment'::text AS kind, p.discussion_chat_id, p.moderators AS allowed
FROM delete_targets t JOIN connections p USING(channel_id) WHERE p.delete_comments
UNION ALL
SELECT d.id,d.channel_id,d.chat_id,d.message_id,d.version,d.tg_date,d.expires_at,s.job_id,
       p.revision,c.decided_by,d.status,d.decision,m.kind,p.discussion_chat_id,p.post_deleters
FROM case_details d JOIN review_cases c ON c.id=d.id JOIN submissions s ON s.id=d.submission_id
JOIN messages m ON (m.chat_id,m.message_id,m.version)=(d.chat_id,d.message_id,d.version)
JOIN message_heads h ON (h.chat_id,h.message_id,h.version)=(m.chat_id,m.message_id,m.version)
JOIN connections p ON p.channel_id=d.channel_id AND p.channel_id=m.chat_id
WHERE EXISTS (SELECT 1 FROM polling_state WHERE delete_after IS NULL OR m.tg_date>delete_after)
  AND p.state='active' AND p.moderate_posts AND p.delete_posts
  AND m.kind='post' AND m.link_status='post' AND m.root_message_id IS NULL AND m.skip_reason IS NULL
  AND s.status='completed' AND s.result->'verdict'->>'schema_version' IN ('5','7','8')
  AND s.result->'verdict'->>'recommendation'='review';
