-- Проект первой миграции, PostgreSQL 16. Только для пустой БД бота.
-- Файл в docs/ не загружается приложением. Транзакцией управляет вызывающая сторона.
-- Один бот, одна пара чатов, одна интеграция на БД. Все даты в UTC.
CREATE TABLE polling_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    bot_id bigint NOT NULL, channel_id bigint NOT NULL, discussion_chat_id bigint NOT NULL,
    next_offset bigint, last_poll_at timestamptz, last_update_at timestamptz,
    CHECK (channel_id <> discussion_chat_id)
);
CREATE TABLE telegram_updates (
    bot_id bigint NOT NULL, update_id bigint NOT NULL, outcome text NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (bot_id, update_id)
);
CREATE TABLE recipients (
    user_id bigint PRIMARY KEY, private_chat_id bigint NOT NULL UNIQUE,
    active boolean NOT NULL DEFAULT true, started_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE discussion_roots (
    discussion_chat_id bigint NOT NULL, root_message_id bigint NOT NULL CHECK (root_message_id > 0),
    channel_id bigint NOT NULL, post_id bigint NOT NULL CHECK (post_id > 0),
    PRIMARY KEY (discussion_chat_id, root_message_id)
);
CREATE TABLE message_heads (
    chat_id bigint NOT NULL, message_id bigint NOT NULL CHECK (message_id > 0),
    version integer NOT NULL DEFAULT 0 CHECK (version >= 0),
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE messages (
    chat_id bigint NOT NULL, message_id bigint NOT NULL, version integer NOT NULL CHECK (version > 0),
    event_id text NOT NULL UNIQUE, kind text NOT NULL CHECK (kind IN ('post','comment')),
    reply_to_message_id bigint, root_message_id bigint,
    link_status text NOT NULL CHECK (link_status IN ('post','pending_link','linked','unlinked')),
    skip_reason text, body text, tg_date timestamptz NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL,
    PRIMARY KEY (chat_id,message_id,version),
    FOREIGN KEY (chat_id,message_id) REFERENCES message_heads,
    FOREIGN KEY (chat_id,root_message_id) REFERENCES discussion_roots,
    CHECK ((kind='post') = (link_status='post')),
    CHECK ((link_status='linked') = (root_message_id IS NOT NULL))
);
CREATE INDEX waiting_parent ON messages(chat_id,reply_to_message_id) WHERE link_status='pending_link';
CREATE INDEX message_expiry ON messages(expires_at) WHERE body IS NOT NULL;

-- Очередь отправки и опроса. Одна строка на версию. Терминальный результат хранится здесь же.
CREATE TABLE submissions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    chat_id bigint NOT NULL, message_id bigint NOT NULL, version integer NOT NULL,
    UNIQUE (chat_id,message_id,version),
    FOREIGN KEY (chat_id,message_id,version) REFERENCES messages,
    status text NOT NULL CHECK (status IN ('pending_submit','submitted','stalled','completed',
        'needs_review','failed','rejected','missing','superseded','expired','protocol_error')),
    payload jsonb, job_id uuid UNIQUE, result jsonb,
    context_snapshot jsonb, next_at timestamptz NOT NULL DEFAULT now(),
    lease_token uuid, lease_until timestamptz, attempts integer NOT NULL DEFAULT 0,
    submitted_at timestamptz, finished_at timestamptz, last_error text,
    CHECK ((lease_token IS NULL) = (lease_until IS NULL)),
    CHECK ((status='pending_submit') = (payload IS NOT NULL)),
    CHECK (job_id IS NULL OR payload IS NULL),
    CHECK (status NOT IN ('submitted','stalled','completed','needs_review','failed','missing') OR job_id IS NOT NULL)
);
CREATE INDEX submissions_due ON submissions(status,next_at,id)
    WHERE status IN ('pending_submit','submitted','stalled');

CREATE TABLE review_cases (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    submission_id bigint NOT NULL UNIQUE REFERENCES submissions,
    status text NOT NULL CHECK (status IN ('open','resolved','superseded','expired')),
    decision text CHECK (decision IN ('keep','delete','acknowledge')),
    decided_by bigint REFERENCES recipients, decided_at timestamptz,
    CHECK ((status='resolved' AND decision IS NOT NULL AND decided_by IS NOT NULL AND decided_at IS NOT NULL)
        OR (status<>'resolved' AND decision IS NULL AND decided_by IS NULL AND decided_at IS NULL))
);
CREATE TABLE notifications (
    case_id bigint NOT NULL REFERENCES review_cases, moderator_id bigint NOT NULL REFERENCES recipients,
    notification_chat_id bigint NOT NULL, chat_message_id bigint,
    delivery_status text NOT NULL CHECK (delivery_status IN ('pending','sending','sent','unknown','failed','cancelled')),
    next_at timestamptz NOT NULL DEFAULT now(), sent_at timestamptz, needs_edit boolean NOT NULL DEFAULT false,
    PRIMARY KEY (case_id,moderator_id), UNIQUE (notification_chat_id,chat_message_id),
    CHECK (delivery_status <> 'sent' OR chat_message_id IS NOT NULL)
);
CREATE TABLE moderation_actions (
    case_id bigint PRIMARY KEY REFERENCES review_cases,
    status text NOT NULL CHECK (status IN ('pending','sending','success','gone','failed','unknown','cancelled')),
    started_at timestamptz, finished_at timestamptz, error_code text
);
CREATE TABLE case_answers (
    case_id bigint NOT NULL REFERENCES review_cases, question text NOT NULL,
    author_id bigint NOT NULL REFERENCES recipients, answer text NOT NULL,
    answered_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (case_id,question)
);

-- Для второго этапа интерфейса. Независимая выборка включает и неотобранные версии.
CREATE TABLE audit_samples (
    submission_id bigint PRIMARY KEY REFERENCES submissions,
    probability numeric NOT NULL CHECK (probability BETWEEN 0 AND 1), selected boolean NOT NULL,
    reviewer_id bigint REFERENCES recipients, card_chat_id bigint, card_message_id bigint,
    answer text CHECK (answer IN ('review','allow','unsure')), answered_at timestamptz,
    UNIQUE (card_chat_id,card_message_id),
    CHECK (answer IS NULL OR (selected AND reviewer_id IS NOT NULL AND answered_at IS NOT NULL))
);
CREATE TABLE stream_views (
    user_id bigint PRIMARY KEY REFERENCES recipients, message_id bigint NOT NULL,
    last_render_hash text, active_until timestamptz NOT NULL
);
CREATE TABLE feedback_outbox (
    feedback_id uuid PRIMARY KEY,
    case_id bigint UNIQUE REFERENCES review_cases,
    audit_submission_id bigint UNIQUE REFERENCES audit_samples,
    payload jsonb NOT NULL, status text NOT NULL CHECK (status IN ('pending','sent','rejected')),
    next_at timestamptz NOT NULL DEFAULT now(), attempts integer NOT NULL DEFAULT 0,
    lease_token uuid, lease_until timestamptz, last_error text,
    CHECK (num_nonnulls(case_id,audit_submission_id)=1),
    CHECK ((lease_token IS NULL) = (lease_until IS NULL)),
    CHECK (payload ? 'feedback_id' AND (payload->>'feedback_id') IS NOT DISTINCT FROM feedback_id::text)
);
CREATE INDEX feedback_due ON feedback_outbox(next_at) WHERE status='pending';
