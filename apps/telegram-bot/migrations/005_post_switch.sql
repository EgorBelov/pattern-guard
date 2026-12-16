-- Do not silently extend an existing owner policy to additional moderators.
UPDATE connections SET delete_posts=false, revision=revision+1
WHERE delete_posts AND NOT (moderators <@ (post_deleters || ARRAY[owner_id]));

CREATE OR REPLACE VIEW moderation_targets AS
SELECT t.*, 'comment'::text AS kind, p.discussion_chat_id, p.moderators AS allowed
FROM delete_targets t JOIN connections p USING(channel_id) WHERE p.delete_comments
UNION ALL
SELECT d.id,d.channel_id,d.chat_id,d.message_id,d.version,d.tg_date,d.expires_at,s.job_id,
       p.revision,c.decided_by,d.status,d.decision,m.kind,p.discussion_chat_id,p.moderators
FROM case_details d JOIN review_cases c ON c.id=d.id JOIN submissions s ON s.id=d.submission_id
JOIN messages m ON (m.chat_id,m.message_id,m.version)=(d.chat_id,d.message_id,d.version)
JOIN message_heads h ON (h.chat_id,h.message_id,h.version)=(m.chat_id,m.message_id,m.version)
JOIN connections p ON p.channel_id=d.channel_id AND p.channel_id=m.chat_id
WHERE EXISTS (SELECT 1 FROM polling_state WHERE delete_after IS NULL OR m.tg_date>delete_after)
  AND p.state='active' AND p.moderate_posts AND p.delete_posts
  AND m.kind='post' AND m.link_status='post' AND m.root_message_id IS NULL AND m.skip_reason IS NULL
  AND s.status='completed' AND s.result->'verdict'->>'schema_version' IN ('5','7','8')
  AND s.result->'verdict'->>'recommendation'='review';

ALTER TABLE connections DROP COLUMN post_deleters;
