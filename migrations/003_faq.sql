-- FAQ для быстрых ответов до вызова основного RAG-агента.
-- Изображения и исходные документы не дублируются: берутся по связям process_id/step_id.
CREATE TABLE IF NOT EXISTS faq_entries (
    id          BIGSERIAL PRIMARY KEY,
    question    TEXT NOT NULL,
    answer      TEXT NOT NULL,
    level       TEXT NOT NULL CHECK (level IN ('process', 'step')),
    process_id  INTEGER NOT NULL REFERENCES processes(id) ON DELETE CASCADE,
    step_id     INTEGER REFERENCES steps(id) ON DELETE CASCADE,
    embedding   vector(1024) NOT NULL,
    is_active   BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT faq_level_step_check CHECK (
        (level = 'process' AND step_id IS NULL)
        OR (level = 'step' AND step_id IS NOT NULL)
    )
);

CREATE INDEX IF NOT EXISTS idx_faq_entries_embedding
    ON faq_entries USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS idx_faq_entries_active ON faq_entries (is_active);
CREATE INDEX IF NOT EXISTS idx_faq_entries_process ON faq_entries (process_id, step_id);

-- Метаданные маршрутизации запросов (request_log создаётся Backend'ом бота).
ALTER TABLE IF EXISTS request_log ADD COLUMN IF NOT EXISTS routing JSONB;
