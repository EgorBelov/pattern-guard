ALTER TABLE review_cases DROP CONSTRAINT review_cases_decision_check,
    ADD CONSTRAINT review_cases_decision_check CHECK (decision IN ('keep','delete','acknowledge','skip'));

ALTER TABLE moderator_panels ADD COLUMN by_time boolean NOT NULL DEFAULT false,
    ADD COLUMN skip_ids bigint[] NOT NULL DEFAULT '{}';

CREATE FUNCTION review_score(result jsonb) RETURNS bigint
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT sum(value::text::integer)
    FROM jsonb_each(CASE WHEN jsonb_typeof(result #> '{verdict,signals}')='object'
                         THEN result #> '{verdict,signals}' ELSE '{}'::jsonb END)
    WHERE value::text ~ '^[0-9]$'
$$;
