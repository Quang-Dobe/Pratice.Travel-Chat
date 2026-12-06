CREATE TABLE IF NOT EXISTS conversations (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL,
    title text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_conversations_user_id_created_at
    ON conversations (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS exports (
    id uuid PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations (id),
    card_id text,
    format text NOT NULL CHECK (format IN ('html', 'docx', 'xlsx', 'csv')),
    file_name text NOT NULL,
    content bytea NOT NULL,
    draft boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_exports_conversation_id
    ON exports (conversation_id);

DROP TABLE IF EXISTS trip_summaries;

CREATE TABLE IF NOT EXISTS chat_summaries (
    conversation_id uuid PRIMARY KEY REFERENCES conversations (id),
    user_id uuid NOT NULL,
    summary text NOT NULL,
    starter text NOT NULL DEFAULT '',
    turn_id text NOT NULL,
    turn_number integer NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE chat_summaries
    ADD COLUMN IF NOT EXISTS turn_number integer NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS ix_chat_summaries_user_id_updated_at
    ON chat_summaries (user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS suggestion_settings (
    user_id uuid PRIMARY KEY,
    enabled boolean NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
