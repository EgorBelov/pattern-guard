-- New submissions record the exact expiry of the version used as context.
ALTER TABLE submissions ADD COLUMN context_expires_at timestamptz;
-- Old snapshots have no version. Use the earliest matching expiry, fail closed
-- if the source cannot be identified. Never substitute a later edited version.
UPDATE submissions s SET context_expires_at=coalesce((
    SELECT min(m.expires_at) FROM messages m
    WHERE m.chat_id=split_part(s.context_snapshot->0->>'message_id',':',1)::bigint
      AND m.message_id=split_part(s.context_snapshot->0->>'message_id',':',2)::bigint
      AND m.body=s.context_snapshot->0->>'text'
), transaction_timestamp())
WHERE s.context_snapshot->0 IS NOT NULL;
CREATE INDEX context_expiry ON submissions(context_expires_at)
    WHERE context_snapshot IS NOT NULL AND context_expires_at IS NOT NULL;

-- Keep only the routing decision when the parent expires, including on late polls.
CREATE FUNCTION without_context(data jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT CASE WHEN data #>> '{verdict,recommendation}' IN ('allow','review')
        THEN jsonb_build_object('verdict',jsonb_build_object('recommendation',data #>> '{verdict,recommendation}'))
    END
$$;

-- Private copies only. Never edit the original chat, post or comment.
CREATE TABLE private_redactions (
    user_id bigint NOT NULL CHECK (user_id>0),
    message_id bigint NOT NULL CHECK (message_id>0),
    next_at timestamptz NOT NULL,
    failed boolean NOT NULL DEFAULT false,
    PRIMARY KEY (user_id,message_id)
);
CREATE INDEX private_redactions_due ON private_redactions(next_at) WHERE NOT failed;

-- Preserve the old delivery address across reassignment or revocation.
CREATE FUNCTION schedule_audit_redaction() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO private_redactions(user_id,message_id,next_at)
    SELECT NEW.card_chat_id,NEW.card_message_id,least(m.expires_at,s.context_expires_at)
    FROM submissions s JOIN messages m USING(chat_id,message_id,version)
    WHERE s.id=NEW.submission_id AND NEW.card_chat_id=NEW.reviewer_id
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END $$;
CREATE TRIGGER audit_redaction AFTER UPDATE OF card_message_id ON audit_samples
    FOR EACH ROW WHEN (NEW.card_message_id IS NOT NULL) EXECUTE FUNCTION schedule_audit_redaction();
INSERT INTO private_redactions(user_id,message_id,next_at)
SELECT a.card_chat_id,a.card_message_id,least(m.expires_at,s.context_expires_at)
FROM audit_samples a JOIN submissions s ON s.id=a.submission_id JOIN messages m USING(chat_id,message_id,version)
WHERE a.card_chat_id=a.reviewer_id AND a.card_message_id IS NOT NULL;

CREATE FUNCTION schedule_stream_redaction() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO private_redactions(user_id,message_id,next_at)
    VALUES (OLD.user_id,OLD.message_id,now()) ON CONFLICT DO NOTHING;
    RETURN OLD;
END $$;
CREATE TRIGGER stream_redaction AFTER DELETE ON stream_views
    FOR EACH ROW WHEN (OLD.message_id IS NOT NULL) EXECUTE FUNCTION schedule_stream_redaction();
