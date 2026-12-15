CREATE TABLE connections (
    channel_id bigint PRIMARY KEY CHECK (channel_id < 0),
    discussion_chat_id bigint NOT NULL UNIQUE CHECK (discussion_chat_id < 0 AND discussion_chat_id <> channel_id),
    channel_title text NOT NULL DEFAULT '', group_title text NOT NULL DEFAULT '',
    owner_id bigint, moderators bigint[] NOT NULL DEFAULT '{}', reviewers bigint[] NOT NULL DEFAULT '{}',
    profile_id text, notify boolean NOT NULL DEFAULT true,
    moderate_posts boolean NOT NULL DEFAULT true, moderate_comments boolean NOT NULL DEFAULT true,
    state text NOT NULL CHECK (state IN ('legacy','active','paused','disconnected')),
    revision bigint NOT NULL DEFAULT 1,
    CHECK (state='legacy' OR (owner_id IS NOT NULL AND owner_id=ANY(moderators) AND profile_id IS NOT NULL)),
    CHECK (NOT (moderators && reviewers))
);
INSERT INTO connections(channel_id, discussion_chat_id, state)
SELECT channel_id, discussion_chat_id, 'legacy' FROM polling_state;
ALTER TABLE polling_state DROP COLUMN channel_id, DROP COLUMN discussion_chat_id;

CREATE TABLE connection_requests (
    user_id bigint PRIMARY KEY REFERENCES recipients, private_chat_id bigint NOT NULL,
    request_id integer NOT NULL, expires_at timestamptz NOT NULL,
    channel_id bigint, discussion_chat_id bigint, profile_id text,
    CHECK (num_nonnulls(channel_id,discussion_chat_id,profile_id) IN (0,3))
);
ALTER TABLE notifications ADD COLUMN requested boolean NOT NULL DEFAULT false;
CREATE INDEX notifications_due ON notifications(next_at,case_id) WHERE delivery_status='pending' OR needs_edit;

CREATE VIEW case_details AS
SELECT c.id, c.status, c.decision, s.id AS submission_id, s.result, s.context_snapshot,
       m.chat_id, m.message_id, m.version, m.kind, m.body, m.tg_date, m.expires_at,
       p.channel_id, p.channel_title, p.group_title, p.moderators, p.state, p.notify,
       (h.version=m.version AND s.status IN ('completed','needs_review') AND c.status='open'
        AND m.link_status IN ('post','linked')) AS current_version
FROM review_cases c JOIN submissions s ON s.id=c.submission_id
JOIN messages m USING(chat_id,message_id,version)
JOIN message_heads h USING(chat_id,message_id)
JOIN connections p ON m.chat_id IN (p.channel_id,p.discussion_chat_id);
