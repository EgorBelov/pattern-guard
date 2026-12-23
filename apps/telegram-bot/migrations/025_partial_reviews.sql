CREATE OR REPLACE FUNCTION is_actionable_review(result jsonb) RETURNS boolean
LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT result #>> '{verdict,schema_version}' IN ('5','7','8','9','11','12','13')
       AND result #>> '{verdict,recommendation}' = 'review'
$$;
