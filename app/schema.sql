CREATE EXTENSION IF NOT EXISTS vector;

CREATE SCHEMA IF NOT EXISTS domain;
CREATE SCHEMA IF NOT EXISTS agent;

CREATE TABLE IF NOT EXISTS domain.accounts (
    tenant_id text PRIMARY KEY,
    name text NOT NULL,
    plan text NOT NULL,
    region text NOT NULL,
    storage_used_gib integer NOT NULL,
    storage_limit_gib integer NOT NULL
);

CREATE TABLE IF NOT EXISTS domain.service_statuses (
    service_id text NOT NULL,
    region text NOT NULL,
    status text NOT NULL,
    incident_id text,
    description text NOT NULL,
    PRIMARY KEY (service_id, region)
);

CREATE SEQUENCE IF NOT EXISTS domain.ticket_seq START 1000;

CREATE TABLE IF NOT EXISTS domain.tickets (
    ticket_id text PRIMARY KEY,
    user_id text NOT NULL,
    tenant_id text NOT NULL,
    service_id text NOT NULL,
    subject text NOT NULL,
    description text NOT NULL,
    priority text NOT NULL,
    status text NOT NULL DEFAULT 'open',
    idempotency_key text,
    request_hash text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS agent.documents (
    document_id text NOT NULL,
    version integer NOT NULL,
    title text NOT NULL,
    text text NOT NULL,
    scope text NOT NULL,
    tenant_id text,
    status text NOT NULL,
    source_kind text NOT NULL,
    PRIMARY KEY (document_id, version)
);

-- Действующая версия документа: самая новая, и только если она не отозвана.
CREATE OR REPLACE VIEW agent.live_documents AS
SELECT * FROM agent.documents d
WHERE status = 'current'
  AND version = (SELECT max(version) FROM agent.documents WHERE document_id = d.document_id);

CREATE TABLE IF NOT EXISTS agent.chunks (
    index_version text NOT NULL,
    chunk_id text NOT NULL,
    document_id text NOT NULL,
    version integer NOT NULL,
    start_char integer NOT NULL,
    text text NOT NULL,
    scope text NOT NULL,
    tenant_id text,
    fingerprint text NOT NULL,
    embedding vector NOT NULL,
    PRIMARY KEY (index_version, chunk_id),
    FOREIGN KEY (document_id, version) REFERENCES agent.documents (document_id, version) ON DELETE CASCADE
);

-- Предложение обращения: неизменяемое содержимое; правка создаёт новую запись, старая становится superseded.
CREATE TABLE IF NOT EXISTS agent.proposals (
    proposal_id text PRIMARY KEY,
    user_id text NOT NULL,
    dialog_id text NOT NULL,
    service_id text NOT NULL,
    subject text NOT NULL,
    description text NOT NULL,
    priority text NOT NULL,
    status text NOT NULL DEFAULT 'pending',  -- pending | superseded | confirmed
    ticket_id text,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Запрос пользователя: его сообщение, ответ и состояние. Диалог — запросы с общими user_id и dialog_id.
-- В историю попадают только запросы в состоянии completed.
CREATE TABLE IF NOT EXISTS agent.requests (
    request_id text PRIMARY KEY,
    user_id text NOT NULL,
    dialog_id text NOT NULL,
    state text NOT NULL DEFAULT 'running',  -- running | completed | limit_reached | error | cancelled
    detail text,
    message text NOT NULL,
    answer text NOT NULL DEFAULT '',
    idempotency_key text,
    result jsonb,  -- итоговое событие done: источники, инструменты, факты памяти, расход
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz
);
ALTER TABLE agent.requests  -- для томов, созданных на шаге 4
    ADD COLUMN IF NOT EXISTS idempotency_key text, ADD COLUMN IF NOT EXISTS result jsonb, DROP COLUMN IF EXISTS memory;
CREATE INDEX IF NOT EXISTS requests_dialog ON agent.requests (user_id, dialog_id, created_at);
-- В одном диалоге выполняется не больше одного запроса; второй получает 409.
CREATE UNIQUE INDEX IF NOT EXISTS requests_one_running ON agent.requests (user_id, dialog_id) WHERE state = 'running';
-- Ключ идемпотентности занят, пока запрос выполняется или завершён; после ошибки и отмены его можно повторить.
CREATE UNIQUE INDEX IF NOT EXISTS requests_idempotency ON agent.requests (user_id, idempotency_key)
    WHERE state IN ('running', 'completed', 'limit_reached');

-- Память пользователя: источник истины. У удалённого факта значение стирается, остаётся признак и версия.
CREATE TABLE IF NOT EXISTS agent.memories (
    user_id text NOT NULL,
    memory_key text NOT NULL,
    version integer NOT NULL DEFAULT 1,
    value text,
    deleted boolean NOT NULL DEFAULT false,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, memory_key),
    CHECK (deleted = (value IS NULL))
);

-- Векторный индекс памяти: может отставать, поэтому запись действительна, только если её версия совпала с memories.
CREATE TABLE IF NOT EXISTS agent.memory_index (
    index_version text NOT NULL,
    user_id text NOT NULL,
    memory_key text NOT NULL,
    version integer NOT NULL,
    embedding vector NOT NULL,
    PRIMARY KEY (index_version, user_id, memory_key)
);
