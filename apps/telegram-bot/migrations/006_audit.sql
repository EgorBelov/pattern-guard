-- Remember the stratum even if the full result is later purged.
ALTER TABLE audit_samples ADD COLUMN sample_class text CHECK (sample_class IN ('allow','review')),
                          ADD COLUMN card_token uuid UNIQUE;
UPDATE audit_samples a SET sample_class=s.result->'verdict'->>'recommendation'
FROM submissions s WHERE s.id=a.submission_id;
ALTER TABLE audit_samples ALTER COLUMN sample_class SET NOT NULL;
CREATE INDEX audit_pending ON audit_samples(reviewer_id,submission_id) WHERE selected AND answer IS NULL;
