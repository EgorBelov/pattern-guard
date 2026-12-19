-- One eligibility check for comments, posts and chat messages.
-- Schema 9 is a scored result. Filtered jobs without scores stay in needs_review.
CREATE FUNCTION is_actionable_review(result jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT result #>> '{verdict,schema_version}' IN ('5','7','8','9')
       AND result #>> '{verdict,recommendation}' = 'review'
$$;

CREATE OR REPLACE VIEW delete_targets AS
SELECT d.id,d.channel_id,d.chat_id,d.message_id,d.version,d.tg_date,d.expires_at,s.job_id,
       p.revision,c.decided_by,d.status,d.decision
FROM case_details d JOIN review_cases c ON c.id=d.id JOIN submissions s ON s.id=d.submission_id
JOIN messages m ON (m.chat_id,m.message_id,m.version)=(d.chat_id,d.message_id,d.version)
JOIN message_heads h ON (h.chat_id,h.message_id,h.version)=(m.chat_id,m.message_id,m.version)
JOIN sources p ON p.channel_id=d.channel_id AND p.discussion_chat_id=m.chat_id
JOIN discussion_roots r ON (r.discussion_chat_id,r.root_message_id,r.channel_id)=
                           (m.chat_id,m.root_message_id,p.channel_id)
WHERE EXISTS (SELECT 1 FROM polling_state WHERE delete_after IS NULL OR m.tg_date>delete_after)
  AND p.state='active' AND p.moderate_comments AND m.kind='comment' AND m.link_status='linked'
  AND m.skip_reason IS NULL AND m.message_id<>m.root_message_id
  AND NOT EXISTS (SELECT 1 FROM discussion_roots x WHERE x.discussion_chat_id=m.chat_id AND x.root_message_id=m.message_id)
  AND s.status='completed' AND is_actionable_review(s.result);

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
  AND s.status='completed' AND is_actionable_review(s.result);
