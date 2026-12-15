ALTER TABLE connections ADD COLUMN pause_reason text;
ALTER TABLE notifications
    ADD COLUMN first_check_at timestamptz,
    ADD COLUMN preflight_failures integer NOT NULL DEFAULT 0,
    ADD COLUMN last_check_error text,
    ADD COLUMN first_send_at timestamptz,
    ADD COLUMN first_sent_at timestamptz;
