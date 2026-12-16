-- NULL excludes historical decisions from automatic feedback delivery.
ALTER TABLE polling_state ADD COLUMN delete_after timestamptz;
ALTER TABLE review_cases ADD COLUMN feedback_due timestamptz;
CREATE INDEX decisions_due ON review_cases(feedback_due) WHERE feedback_due IS NOT NULL;
ALTER TABLE notifications ADD COLUMN delete_offered boolean NOT NULL DEFAULT false,
                          ADD COLUMN asking boolean NOT NULL DEFAULT false;
ALTER TABLE moderation_actions ADD COLUMN card_id bigint;
CREATE INDEX actions_pending ON moderation_actions(case_id) WHERE status='pending';

CREATE VIEW delete_targets AS
SELECT d.id,d.channel_id,d.chat_id,d.message_id,d.version,d.tg_date,d.expires_at,s.job_id,
       p.revision,c.decided_by,d.status,d.decision
FROM case_details d JOIN review_cases c ON c.id=d.id JOIN submissions s ON s.id=d.submission_id
JOIN messages m ON (m.chat_id,m.message_id,m.version)=(d.chat_id,d.message_id,d.version)
JOIN message_heads h ON (h.chat_id,h.message_id,h.version)=(m.chat_id,m.message_id,m.version)
JOIN connections p ON p.channel_id=d.channel_id AND p.discussion_chat_id=m.chat_id
JOIN discussion_roots r ON (r.discussion_chat_id,r.root_message_id,r.channel_id)=
                           (m.chat_id,m.root_message_id,p.channel_id)
WHERE EXISTS (SELECT 1 FROM polling_state WHERE delete_after IS NULL OR m.tg_date>delete_after)
  AND p.state='active' AND p.moderate_comments AND m.kind='comment' AND m.link_status='linked'
  AND m.skip_reason IS NULL AND m.message_id<>m.root_message_id
  AND NOT EXISTS (SELECT 1 FROM discussion_roots x WHERE x.discussion_chat_id=m.chat_id AND x.root_message_id=m.message_id)
  AND s.status='completed' AND s.result->'verdict'->>'schema_version' IN ('5','7','8')
  AND s.result->'verdict'->>'recommendation'='review';
