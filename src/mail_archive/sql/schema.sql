BEGIN;

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS import_sources (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_key text NOT NULL UNIQUE,
    path text NOT NULL,
    size_bytes bigint NOT NULL,
    modified_at timestamptz,
    started_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    messages_seen bigint NOT NULL DEFAULT 0,
    messages_inserted bigint NOT NULL DEFAULT 0,
    errors bigint NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS contacts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    display_name text,
    normalized_name text GENERATED ALWAYS AS
        (lower(regexp_replace(coalesce(display_name, ''), '\s+', ' ', 'g'))) STORED,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS email_addresses (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    address text NOT NULL,
    normalized_address text GENERATED ALWAYS AS (lower(address)) STORED UNIQUE,
    contact_id bigint REFERENCES contacts(id),
    first_seen_at timestamptz,
    last_seen_at timestamptz
);

CREATE TABLE IF NOT EXISTS threads (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    external_thread_id text UNIQUE,
    normalized_subject text,
    first_message_at timestamptz,
    last_message_at timestamptz
);

CREATE TABLE IF NOT EXISTS messages (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    message_id text,
    content_hash char(64) NOT NULL UNIQUE,
    thread_id bigint REFERENCES threads(id),
    parent_message_id text,
    sent_at timestamptz,
    received_at timestamptz,
    subject text,
    normalized_subject text,
    body_text text,
    body_html text,
    snippet text,
    headers jsonb NOT NULL DEFAULT '{}'::jsonb,
    raw_message bytea NOT NULL,
    raw_size_bytes bigint NOT NULL,
    has_attachments boolean NOT NULL DEFAULT false,
    is_draft boolean NOT NULL DEFAULT false,
    search_document tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('english', coalesce(subject, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(body_text, '')), 'B') ||
        setweight(to_tsvector('simple', coalesce(headers->>'from', '') || ' ' ||
            coalesce(headers->>'to', '') || ' ' || coalesce(headers->>'cc', '')), 'C')
    ) STORED,
    imported_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT message_id_nonempty CHECK (message_id IS NULL OR message_id <> '')
);

CREATE UNIQUE INDEX IF NOT EXISTS messages_message_id_uq
    ON messages (message_id) WHERE message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS messages_sent_at_idx ON messages (sent_at DESC);
CREATE INDEX IF NOT EXISTS messages_thread_idx ON messages (thread_id, sent_at);
CREATE INDEX IF NOT EXISTS messages_search_idx ON messages USING gin (search_document);
CREATE INDEX IF NOT EXISTS messages_subject_trgm_idx ON messages USING gin (subject gin_trgm_ops);

CREATE TABLE IF NOT EXISTS message_addresses (
    message_id bigint NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    address_id bigint NOT NULL REFERENCES email_addresses(id),
    role text NOT NULL CHECK (role IN ('from', 'sender', 'reply_to', 'to', 'cc', 'bcc')),
    display_name text,
    position integer NOT NULL DEFAULT 0,
    PRIMARY KEY (message_id, role, address_id)
);
CREATE INDEX IF NOT EXISTS message_addresses_address_idx
    ON message_addresses (address_id, role, message_id);

CREATE TABLE IF NOT EXISTS attachments (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    message_id bigint NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    part_path text NOT NULL,
    filename text,
    content_type text NOT NULL,
    content_disposition text,
    content_id text,
    size_bytes bigint NOT NULL,
    sha256 char(64) NOT NULL,
    content bytea NOT NULL,
    extracted_text text,
    search_document tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('simple', coalesce(filename, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(extracted_text, '')), 'B')
    ) STORED,
    UNIQUE (message_id, part_path)
);
CREATE INDEX IF NOT EXISTS attachments_sha_idx ON attachments (sha256);
CREATE INDEX IF NOT EXISTS attachments_search_idx ON attachments USING gin (search_document);

CREATE TABLE IF NOT EXISTS message_labels (
    message_id bigint NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    label text NOT NULL,
    PRIMARY KEY (message_id, label)
);

CREATE TABLE IF NOT EXISTS message_imports (
    source_id bigint NOT NULL REFERENCES import_sources(id) ON DELETE CASCADE,
    source_sequence bigint NOT NULL,
    message_id bigint NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    source_offset bigint,
    PRIMARY KEY (source_id, source_sequence)
);

CREATE TABLE IF NOT EXISTS import_errors (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_id bigint NOT NULL REFERENCES import_sources(id) ON DELETE CASCADE,
    source_sequence bigint,
    error_type text NOT NULL,
    error_message text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS public_inbox_cursors (
    source_id bigint PRIMARY KEY REFERENCES import_sources(id) ON DELETE CASCADE,
    repository_path text NOT NULL,
    ref text NOT NULL,
    last_commit char(40),
    commits_seen bigint NOT NULL DEFAULT 0,
    messages_inserted bigint NOT NULL DEFAULT 0,
    errors bigint NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (repository_path, ref)
);

-- Facts are populated later by an agent/extraction job. They let an agent search
-- purchases, pitches, meetings and relationships without forcing those concepts
-- into a rigid mail-ingestion schema.
CREATE TABLE IF NOT EXISTS extracted_facts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    message_id bigint NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    fact_type text NOT NULL,
    subject text,
    predicate text NOT NULL,
    object_text text,
    object_json jsonb,
    event_at timestamptz,
    amount numeric(18, 4),
    currency char(3),
    confidence real NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    extractor text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS facts_type_date_idx ON extracted_facts (fact_type, event_at DESC);
CREATE INDEX IF NOT EXISTS facts_message_idx ON extracted_facts (message_id);
CREATE INDEX IF NOT EXISTS facts_text_trgm_idx ON extracted_facts USING gin
    ((coalesce(subject, '') || ' ' || coalesce(predicate, '') || ' ' || coalesce(object_text, '')) gin_trgm_ops);

-- Provider/model agnostic embedding storage. Arrays avoid requiring pgvector.
-- For ANN search, install pgvector and add a model-specific vector column/index.
CREATE TABLE IF NOT EXISTS message_embeddings (
    message_id bigint NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    chunk_no integer NOT NULL,
    model text NOT NULL,
    dimensions integer NOT NULL,
    embedding real[] NOT NULL,
    chunk_text text NOT NULL,
    start_offset integer,
    end_offset integer,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (message_id, model, chunk_no),
    CHECK (dimensions = cardinality(embedding))
);

CREATE OR REPLACE VIEW searchable_mail AS
SELECT m.id, m.message_id, m.sent_at, m.subject, m.snippet, m.body_text,
       m.search_document,
       string_agg(DISTINCT CASE WHEN ma.role = 'from' THEN ea.address END, ', ') AS from_addresses,
       string_agg(DISTINCT CASE WHEN ma.role IN ('to','cc','bcc') THEN ea.address END, ', ') AS recipient_addresses,
       string_agg(DISTINCT ml.label, ', ') AS labels
FROM messages m
LEFT JOIN message_addresses ma ON ma.message_id = m.id
LEFT JOIN email_addresses ea ON ea.id = ma.address_id
LEFT JOIN message_labels ml ON ml.message_id = m.id
GROUP BY m.id;

INSERT INTO schema_migrations(version) VALUES ('001') ON CONFLICT DO NOTHING;
COMMIT;
