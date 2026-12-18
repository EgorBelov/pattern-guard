ALTER TABLE sources
    ADD COLUMN profile_source_key uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    ADD COLUMN profile_version_id uuid,
    ADD CHECK (profile_version_id IS NULL OR profile_id IS NOT NULL);

CREATE FUNCTION guard_profile_source_key() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.profile_source_key IS DISTINCT FROM NEW.profile_source_key THEN
        RAISE EXCEPTION 'immutable profile source key' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER immutable_profile_source BEFORE UPDATE OF profile_source_key ON sources
    FOR EACH ROW EXECUTE FUNCTION guard_profile_source_key();

-- A pending reply may be linked after the owner has switched profiles.
ALTER TABLE messages ADD COLUMN intake_profile_id text, ADD COLUMN intake_version_id uuid,
    ADD CHECK (intake_version_id IS NULL OR intake_profile_id IS NOT NULL);
UPDATE messages m SET intake_profile_id=s.profile_id
FROM source_chats b JOIN sources s USING(source_id)
WHERE m.chat_id=b.chat_id AND m.link_status='pending_link';
