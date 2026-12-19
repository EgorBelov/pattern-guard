ALTER TABLE sources ADD COLUMN auto_comments timestamptz, ADD COLUMN auto_chat timestamptz;
ALTER TABLE messages ADD COLUMN auto_revision bigint;
ALTER TABLE moderation_actions ADD COLUMN automatic boolean NOT NULL DEFAULT false;
ALTER TABLE review_cases ADD COLUMN auto_error text;

CREATE FUNCTION reset_automation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.state <> 'active' OR NEW.owner_id IS DISTINCT FROM OLD.owner_id
       OR NOT NEW.delete_comments OR NOT NEW.moderate_comments THEN
        NEW.auto_comments := NULL;
    END IF;
    IF NEW.state <> 'active' OR NEW.owner_id IS DISTINCT FROM OLD.owner_id
       OR NOT NEW.delete_chat OR NOT NEW.moderate_chat THEN
        NEW.auto_chat := NULL;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER sources_reset_automation BEFORE UPDATE ON sources
FOR EACH ROW EXECUTE FUNCTION reset_automation();

CREATE VIEW auto_targets AS
SELECT t.*,p.owner_id,s.result->'verdict' AS verdict,s.context_expires_at
FROM moderation_targets t JOIN sources p USING(source_id)
JOIN messages m ON (m.chat_id,m.message_id,m.version)=(t.chat_id,t.message_id,t.version)
JOIN submissions s ON (s.chat_id,s.message_id,s.version)=(m.chat_id,m.message_id,m.version)
JOIN recipients r ON r.user_id=p.owner_id AND r.active AND r.private_chat_id=p.owner_id
WHERE p.owner_id=ANY(t.allowed) AND m.auto_revision=p.revision
  AND t.tg_date>CASE t.kind WHEN 'comment' THEN p.auto_comments WHEN 'chat_message' THEN p.auto_chat END;
