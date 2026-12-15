-- 002_hybrid_search.sql — гибридный поиск: полнотекстовый (ключевые слова) + векторный.
-- Для чанков индекс по to_tsvector уже есть в 001_init.sql (idx_chunks_content_fts).
-- Здесь добавляем такой же индекс по процессам (название + описание).
-- Миграция идемпотентна: применяется командой `python main.py init-db`.

CREATE INDEX IF NOT EXISTS idx_processes_fts ON processes USING gin (
    to_tsvector('russian', coalesce(title, '') || ' ' || coalesce(description, ''))
);
