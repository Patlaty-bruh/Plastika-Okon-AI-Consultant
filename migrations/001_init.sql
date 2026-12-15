-- 001_init.sql — базовая схема RAG-базы знаний по документации 1С:ERP.
-- Применяется командой `python main.py init-db` (или автоматически при первом старте
-- контейнера db: каталог migrations монтируется в /docker-entrypoint-initdb.d).

CREATE EXTENSION IF NOT EXISTS vector;

-- Информация о модели эмбеддингов: нужна, чтобы понять, какими векторами заполнены
-- таблицы, и пересоздать их при смене модели. Строка всегда одна (id = 1).
CREATE TABLE IF NOT EXISTS embedding_meta (
    id                SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    model_name        TEXT NOT NULL,
    model_revision    TEXT,
    dimension         INTEGER NOT NULL,
    query_instruction TEXT,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Процесс (документ-инструкция).
CREATE TABLE IF NOT EXISTS processes (
    id               BIGSERIAL PRIMARY KEY,
    title            TEXT NOT NULL,
    description      TEXT,
    embedding        vector(1024),
    source_file_path TEXT NOT NULL UNIQUE,
    source_file_name TEXT NOT NULL,
    content_hash     TEXT NOT NULL,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Шаг процесса. Шаги процесса линейны: previous_step_id / next_step_id.
CREATE TABLE IF NOT EXISTS steps (
    id                BIGSERIAL PRIMARY KEY,
    process_id        BIGINT NOT NULL REFERENCES processes (id) ON DELETE CASCADE,
    order_number      INTEGER NOT NULL,
    title             TEXT NOT NULL,
    short_description TEXT,
    content           TEXT NOT NULL,
    previous_step_id  BIGINT REFERENCES steps (id) ON DELETE SET NULL,
    next_step_id      BIGINT REFERENCES steps (id) ON DELETE SET NULL,
    UNIQUE (process_id, order_number)
);

-- Смысловой чанк шага и его вектор.
CREATE TABLE IF NOT EXISTS chunks (
    id           BIGSERIAL PRIMARY KEY,
    step_id      BIGINT NOT NULL REFERENCES steps (id) ON DELETE CASCADE,
    order_number INTEGER NOT NULL,
    content      TEXT NOT NULL,
    embedding    vector(1024),
    UNIQUE (step_id, order_number)
);

-- Изображение шага: файл на диске + подпись и пояснение «Красной рамкой выделено».
CREATE TABLE IF NOT EXISTS images (
    id           BIGSERIAL PRIMARY KEY,
    step_id      BIGINT NOT NULL REFERENCES steps (id) ON DELETE CASCADE,
    image_path   TEXT NOT NULL,
    description  TEXT,
    caption      TEXT,
    highlights   TEXT,
    order_number INTEGER NOT NULL DEFAULT 1,
    UNIQUE (step_id, order_number)
);

CREATE INDEX IF NOT EXISTS idx_steps_process ON steps (process_id, order_number);
CREATE INDEX IF NOT EXISTS idx_chunks_step ON chunks (step_id, order_number);
CREATE INDEX IF NOT EXISTS idx_images_step ON images (step_id, order_number);
CREATE INDEX IF NOT EXISTS idx_chunks_embedding ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS idx_processes_embedding ON processes USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS idx_processes_source ON processes (source_file_path);
CREATE INDEX IF NOT EXISTS idx_chunks_content_fts ON chunks USING gin (to_tsvector('russian', content));
