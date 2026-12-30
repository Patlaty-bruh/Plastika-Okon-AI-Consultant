"""Хранение RAG-базы в PostgreSQL (pgvector): схема, запись, векторный поиск."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import psycopg
from pgvector.psycopg import register_vector

from rag1c.config import Settings
from rag1c.db import get_database_pool
from rag1c.extract import ExtractedProcess

log = logging.getLogger(__name__)


@dataclass
class ChunkPayload:
    order_number: int
    content: str
    embedding: np.ndarray


@dataclass
class ImagePayload:
    order_number: int
    image_path: str
    description: str | None
    caption: str | None
    highlights: str | None


@dataclass
class StepPayload:
    order_number: int
    title: str
    short_description: str
    content: str
    chunks: list[ChunkPayload] = field(default_factory=list)
    images: list[ImagePayload] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class KnowledgeStore:
    """Хранилище знаний; на время жизни объекта арендует соединение из общего пула."""

    def __init__(self, settings: Settings, *, pool=None) -> None:
        self._settings = settings
        self._pool = pool or get_database_pool(settings)
        self._conn_ctx = None
        self._conn = None
        try:
            self._conn_ctx = self._pool.connection()
            self._conn = self._conn_ctx.__enter__()
        except Exception:
            if self._conn_ctx is not None:
                self._conn_ctx.__exit__(*sys.exc_info())
            raise

    def close(self) -> None:
        ctx, self._conn_ctx = self._conn_ctx, None
        self._conn = None
        if ctx is not None:
            ctx.__exit__(None, None, None)
            log.debug("Соединение с БД возвращено в пул")

    def __enter__(self) -> "KnowledgeStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        ctx, self._conn_ctx = self._conn_ctx, None
        self._conn = None
        if ctx is not None:
            ctx.__exit__(*exc_info)

    # ---------- схема ----------

    def apply_migrations(self) -> list[str]:
        applied: list[str] = []
        files = sorted(Path(self._settings.migrations_dir).glob("*.sql"))
        if not files:
            raise FileNotFoundError(
                f"В каталоге миграций {self._settings.migrations_dir} нет .sql файлов"
            )
        for path in files:
            log.info("Применение миграции %s", path.name)
            with self._conn.transaction():
                self._conn.execute(path.read_text(encoding="utf-8"))
            applied.append(path.name)
        return applied

    # ---------- модель эмбеддингов ----------

    def get_embedding_meta(self) -> dict | None:
        row = self._conn.execute(
            "SELECT model_name, model_revision, dimension, query_instruction, updated_at "
            "FROM embedding_meta WHERE id = 1"
        ).fetchone()
        if row is None:
            return None
        return {
            "model_name": row[0],
            "model_revision": row[1],
            "dimension": row[2],
            "query_instruction": row[3],
            "updated_at": row[4],
        }

    def set_embedding_meta(
        self, model_name: str, model_revision: str | None, dimension: int, query_instruction: str
    ) -> None:
        with self._conn.transaction():
            self._conn.execute(
                """
                INSERT INTO embedding_meta (id, model_name, model_revision, dimension, query_instruction, updated_at)
                VALUES (1, %s, %s, %s, %s, now())
                ON CONFLICT (id) DO UPDATE SET
                    model_name = EXCLUDED.model_name,
                    model_revision = EXCLUDED.model_revision,
                    dimension = EXCLUDED.dimension,
                    query_instruction = EXCLUDED.query_instruction,
                    updated_at = now()
                """,
                (model_name, model_revision, dimension, query_instruction),
            )

    # ---------- запись ----------

    def get_process_hash(self, source_file_path: str) -> str | None:
        row = self._conn.execute(
            "SELECT content_hash FROM processes WHERE source_file_path = %s",
            (source_file_path,),
        ).fetchone()
        return row[0] if row else None

    def delete_process(self, source_file_path: str) -> None:
        with self._conn.transaction():
            self._conn.execute(
                "DELETE FROM processes WHERE source_file_path = %s", (source_file_path,)
            )

    def save_process(
        self,
        process: ExtractedProcess,
        embedding: np.ndarray,
        steps: list[StepPayload],
    ) -> dict[str, int]:
        """Идемпотентно сохранить процесс: старые записи документа удаляются (каскад)."""
        counts = {"processes": 1, "steps": 0, "chunks": 0, "images": 0}
        with self._conn.transaction():
            self._conn.execute(
                "DELETE FROM processes WHERE source_file_path = %s",
                (process.source_file_path,),
            )
            row = self._conn.execute(
                """
                INSERT INTO processes
                    (title, description, embedding, source_file_path, source_file_name, content_hash, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, now())
                RETURNING id
                """,
                (
                    process.title,
                    process.description or None,
                    np.asarray(embedding, dtype=np.float32),
                    process.source_file_path,
                    process.source_file_name,
                    process.content_hash,
                ),
            ).fetchone()
            assert row is not None
            process_id = row[0]

            step_ids: list[int] = []
            for step in steps:
                step_row = self._conn.execute(
                    """
                    INSERT INTO steps (process_id, order_number, title, short_description, content)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        process_id,
                        step.order_number,
                        step.title,
                        step.short_description,
                        step.content,
                    ),
                ).fetchone()
                assert step_row is not None
                step_id = step_row[0]
                step_ids.append(step_id)
                counts["steps"] += 1

                for chunk in step.chunks:
                    self._conn.execute(
                        """
                        INSERT INTO chunks (step_id, order_number, content, embedding)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (
                            step_id,
                            chunk.order_number,
                            chunk.content,
                            np.asarray(chunk.embedding, dtype=np.float32),
                        ),
                    )
                    counts["chunks"] += 1

                for image in step.images:
                    self._conn.execute(
                        """
                        INSERT INTO images (step_id, image_path, description, caption, highlights, order_number)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (
                            step_id,
                            image.image_path,
                            image.description,
                            image.caption,
                            image.highlights,
                            image.order_number,
                        ),
                    )
                    counts["images"] += 1

            for i, step_id in enumerate(step_ids):
                prev_id = step_ids[i - 1] if i > 0 else None
                next_id = step_ids[i + 1] if i + 1 < len(step_ids) else None
                self._conn.execute(
                    "UPDATE steps SET previous_step_id = %s, next_step_id = %s WHERE id = %s",
                    (prev_id, next_id, step_id),
                )
        return counts

    # ---------- чтение ----------

    def list_processes(self, name_filter: str | None = None) -> list[dict]:
        sql = """
            SELECT p.id, p.title, p.source_file_name, p.source_file_path,
                   (SELECT count(*) FROM steps s WHERE s.process_id = p.id) AS step_count,
                   (SELECT count(*) FROM chunks c JOIN steps s ON s.id = c.step_id
                     WHERE s.process_id = p.id) AS chunk_count,
                   (SELECT count(*) FROM images i JOIN steps s ON s.id = i.step_id
                     WHERE s.process_id = p.id) AS image_count,
                   p.embedding IS NOT NULL AS has_embedding
            FROM processes p
        """
        params: list[object] = []
        if name_filter:
            sql += " WHERE p.title ILIKE %s OR p.source_file_name ILIKE %s"
            params = [f"%{name_filter}%", f"%{name_filter}%"]
        sql += " ORDER BY p.source_file_name, p.id"
        rows = self._conn.execute(sql, params).fetchall()
        keys = [
            "id", "title", "source_file_name", "source_file_path", "step_count",
            "chunk_count", "image_count", "has_embedding",
        ]
        return [dict(zip(keys, r)) for r in rows]

    def get_process_tree(self, process_id: int) -> dict:
        proc = self._conn.execute(
            "SELECT id, title, description, source_file_path, source_file_name, content_hash "
            "FROM processes WHERE id = %s",
            (process_id,),
        ).fetchone()
        if proc is None:
            raise KeyError(process_id)
        process = {
            "id": proc[0], "title": proc[1], "description": proc[2],
            "source_file_path": proc[3], "source_file_name": proc[4], "content_hash": proc[5],
            "steps": [],
        }
        steps = self._conn.execute(
            """
            SELECT id, order_number, title, short_description, content, previous_step_id, next_step_id
            FROM steps WHERE process_id = %s ORDER BY order_number
            """,
            (process_id,),
        ).fetchall()
        for s in steps:
            step = {
                "id": s[0], "order_number": s[1], "title": s[2], "short_description": s[3],
                "content": s[4], "previous_step_id": s[5], "next_step_id": s[6],
                "chunks": [], "images": [],
            }
            chunks = self._conn.execute(
                "SELECT id, order_number, content, embedding IS NOT NULL FROM chunks "
                "WHERE step_id = %s ORDER BY order_number",
                (s[0],),
            ).fetchall()
            step["chunks"] = [
                {"id": c[0], "order_number": c[1], "content": c[2], "has_embedding": c[3]}
                for c in chunks
            ]
            images = self._conn.execute(
                "SELECT id, order_number, image_path, description, caption, highlights FROM images "
                "WHERE step_id = %s ORDER BY order_number",
                (s[0],),
            ).fetchall()
            step["images"] = [
                {
                    "id": i[0], "order_number": i[1], "image_path": i[2],
                    "description": i[3], "caption": i[4], "highlights": i[5],
                }
                for i in images
            ]
            process["steps"].append(step)
        return process

    # ---------- поиск ----------

    def search_processes(
        self,
        query_vec: np.ndarray,
        limit: int = 5,
        process_id: int | None = None,
    ) -> list[dict]:
        """Векторный поиск по процессам; при заданном process_id — только этот процесс."""
        vec = np.asarray(query_vec, dtype=np.float32)
        sql = """
            SELECT p.id, p.title, p.description, p.source_file_name, p.source_file_path,
                   1 - (p.embedding <=> %s) AS similarity
            FROM processes p
            WHERE p.embedding IS NOT NULL
        """
        params: list[object] = [vec]
        if process_id is not None:
            sql += " AND p.id = %s"
            params.append(process_id)
        sql += " ORDER BY p.embedding <=> %s LIMIT %s"
        params.extend([vec, limit])
        rows = self._conn.execute(sql, params).fetchall()
        keys = [
            "id", "title", "description", "source_file_name", "source_file_path",
            "similarity",
        ]
        return [dict(zip(keys, r)) for r in rows]

    def search_chunks(
        self,
        query_vec: np.ndarray,
        limit: int = 5,
        process_id: int | None = None,
    ) -> list[dict]:
        """Векторный поиск по чанкам; при заданном process_id — только чанки этого процесса."""
        vec = np.asarray(query_vec, dtype=np.float32)
        sql = """
            SELECT c.id, c.step_id, c.order_number, c.content,
                   1 - (c.embedding <=> %s) AS similarity,
                   s.order_number AS step_order, s.title AS step_title,
                   p.id AS process_id, p.title AS process_title,
                   p.source_file_name, p.source_file_path
            FROM chunks c
            JOIN steps s ON s.id = c.step_id
            JOIN processes p ON p.id = s.process_id
            WHERE c.embedding IS NOT NULL
        """
        params: list[object] = [vec]
        if process_id is not None:
            sql += " AND s.process_id = %s"
            params.append(process_id)
        sql += " ORDER BY c.embedding <=> %s LIMIT %s"
        params.extend([vec, limit])
        rows = self._conn.execute(sql, params).fetchall()
        keys = [
            "id", "step_id", "order_number", "content", "similarity", "step_order",
            "step_title", "process_id", "process_title", "source_file_name",
            "source_file_path",
        ]
        return [dict(zip(keys, r)) for r in rows]

    # ---------- поиск по ключевым словам (полнотекстовый, русский словарь) ----------

    def _plain_tsquery(self, query_text: str, *, any_word: bool = False) -> str | None:
        """Текст запроса → tsquery (русский словарь).

        `any_word=False` — все значимые слова запроса (AND), `any_word=True` — любое из них (OR).
        None — если значимых слов нет (одни стоп-слова или пустой запрос).
        """
        row = self._conn.execute(
            "SELECT plainto_tsquery('russian', %s)::text", (query_text,)
        ).fetchone()
        text = (row[0] if row else "") or ""
        if not text:
            return None
        return text.replace(" & ", " | ") if any_word else text

    def search_processes_lexical(
        self, query_text: str, limit: int = 5, process_id: int | None = None
    ) -> list[dict]:
        """Полнотекстовый поиск по процессам (название + описание).

        Сначала ищутся процессы, где встречаются все значимые слова запроса (AND, поле
        `match="all"`), а если таких нет — где встречается хотя бы одно слово (OR, `match="any"`).
        """
        for any_word in (False, True):
            tsquery = self._plain_tsquery(query_text, any_word=any_word)
            if tsquery is None:
                return []
            sql = """
                SELECT p.id, p.title, p.description, p.source_file_name, p.source_file_path,
                       ts_rank_cd(
                           to_tsvector('russian', coalesce(p.title, '') || ' ' || coalesce(p.description, '')),
                           %s::tsquery
                       ) AS rank
                FROM processes p
                WHERE to_tsvector('russian', coalesce(p.title, '') || ' ' || coalesce(p.description, ''))
                      @@ %s::tsquery
            """
            params: list[object] = [tsquery, tsquery]
            if process_id is not None:
                sql += " AND p.id = %s"
                params.append(process_id)
            sql += " ORDER BY rank DESC, p.id LIMIT %s"
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            if rows:
                keys = [
                    "id", "title", "description", "source_file_name", "source_file_path", "rank",
                ]
                hits = [dict(zip(keys, r)) for r in rows]
                match = "any" if any_word else "all"
                for h in hits:
                    h["match"] = match
                return hits
        return []

    def search_chunks_lexical(
        self, query_text: str, limit: int = 5, process_id: int | None = None
    ) -> list[dict]:
        """Полнотекстовый поиск по чанкам (content): AND (`match="all"`), иначе OR (`match="any"`)."""
        for any_word in (False, True):
            tsquery = self._plain_tsquery(query_text, any_word=any_word)
            if tsquery is None:
                return []
            sql = """
                SELECT c.id, c.step_id, c.order_number, c.content,
                       ts_rank_cd(to_tsvector('russian', c.content), %s::tsquery) AS rank,
                       s.order_number AS step_order, s.title AS step_title,
                       p.id AS process_id, p.title AS process_title,
                       p.source_file_name, p.source_file_path
                FROM chunks c
                JOIN steps s ON s.id = c.step_id
                JOIN processes p ON p.id = s.process_id
                WHERE to_tsvector('russian', c.content) @@ %s::tsquery
            """
            params: list[object] = [tsquery, tsquery]
            if process_id is not None:
                sql += " AND s.process_id = %s"
                params.append(process_id)
            sql += " ORDER BY rank DESC, c.id LIMIT %s"
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            if rows:
                keys = [
                    "id", "step_id", "order_number", "content", "rank", "step_order",
                    "step_title", "process_id", "process_title", "source_file_name",
                    "source_file_path",
                ]
                hits = [dict(zip(keys, r)) for r in rows]
                match = "any" if any_word else "all"
                for h in hits:
                    h["match"] = match
                return hits
        return []

    # ---------- связанные сущности для retrieval ----------

    def get_processes_by_ids(self, process_ids: list[int]) -> list[dict]:
        if not process_ids:
            return []
        rows = self._conn.execute(
            """
            SELECT id, title, description, source_file_path, source_file_name
            FROM processes WHERE id = ANY(%s) ORDER BY id
            """,
            (list(process_ids),),
        ).fetchall()
        keys = ["id", "title", "description", "source_file_path", "source_file_name"]
        return [dict(zip(keys, r)) for r in rows]

    def get_steps_by_ids(self, step_ids: list[int]) -> list[dict]:
        if not step_ids:
            return []
        rows = self._conn.execute(
            """
            SELECT id, process_id, order_number, title, short_description, content,
                   previous_step_id, next_step_id
            FROM steps WHERE id = ANY(%s)
            ORDER BY process_id, order_number, id
            """,
            (list(step_ids),),
        ).fetchall()
        keys = [
            "id", "process_id", "order_number", "title", "short_description", "content",
            "previous_step_id", "next_step_id",
        ]
        return [dict(zip(keys, r)) for r in rows]

    def get_images_by_step_ids(self, step_ids: list[int]) -> list[dict]:
        if not step_ids:
            return []
        rows = self._conn.execute(
            """
            SELECT id, step_id, order_number, image_path, description, caption, highlights
            FROM images WHERE step_id = ANY(%s)
            ORDER BY step_id, order_number, id
            """,
            (list(step_ids),),
        ).fetchall()
        keys = [
            "id", "step_id", "order_number", "image_path", "description", "caption",
            "highlights",
        ]
        return [dict(zip(keys, r)) for r in rows]


    # ---------- FAQ ----------

    @staticmethod
    def _faq_dict(row: tuple, keys: list[str]) -> dict:
        data = dict(zip(keys, row))
        embedding = data.get("embedding")
        if embedding is not None:
            # pgvector возвращает свой Vector (не итерируемый напрямую)
            if hasattr(embedding, "to_list"):
                embedding = embedding.to_list()
            elif hasattr(embedding, "tolist"):
                embedding = embedding.tolist()
            data["embedding"] = [float(value) for value in embedding]
        return data

    _FAQ_KEYS = [
        "id", "question", "answer", "level", "process_id", "step_id", "embedding", "is_active",
    ]

    def create_faq(
        self,
        question: str,
        answer: str,
        level: str,
        process_id: int,
        step_id: int | None,
        embedding: np.ndarray,
    ) -> dict:
        row = self._conn.execute(
            """
            INSERT INTO faq_entries
                (question, answer, level, process_id, step_id, embedding, is_active, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, TRUE, now())
            RETURNING id, question, answer, level, process_id, step_id, embedding, is_active
            """,
            (
                question, answer, level, process_id, step_id,
                np.asarray(embedding, dtype=np.float32),
            ),
        ).fetchone()
        assert row is not None
        return self._faq_dict(row, self._FAQ_KEYS)

    def get_faq(self, faq_id: int) -> dict | None:
        row = self._conn.execute(
            """
            SELECT id, question, answer, level, process_id, step_id, embedding, is_active
            FROM faq_entries WHERE id = %s
            """,
            (faq_id,),
        ).fetchone()
        return self._faq_dict(row, self._FAQ_KEYS) if row else None

    def list_faq(self, *, active_only: bool = False) -> list[dict]:
        sql = (
            "SELECT id, question, answer, level, process_id, step_id, embedding, is_active "
            "FROM faq_entries"
        )
        if active_only:
            sql += " WHERE is_active"
        sql += " ORDER BY id"
        rows = self._conn.execute(sql).fetchall()
        return [self._faq_dict(row, self._FAQ_KEYS) for row in rows]

    def update_faq(self, faq_id: int, fields: dict) -> dict | None:
        allowed = {
            "question", "answer", "level", "process_id", "step_id", "is_active", "embedding",
        }
        assignments: list[str] = []
        values: list[object] = []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"Недопустимое поле FAQ: {key}")
            if key == "embedding" and value is not None:
                value = np.asarray(value, dtype=np.float32)
            assignments.append(f"{key} = %s")
            values.append(value)
        if not assignments:
            return self.get_faq(faq_id)
        assignments.append("updated_at = now()")
        values.append(faq_id)
        row = self._conn.execute(
            f"""
            UPDATE faq_entries SET {', '.join(assignments)}
            WHERE id = %s
            RETURNING id, question, answer, level, process_id, step_id, embedding, is_active
            """,
            values,
        ).fetchone()
        return self._faq_dict(row, self._FAQ_KEYS) if row else None

    def set_faq_active(self, faq_id: int, active: bool) -> dict | None:
        row = self._conn.execute(
            """
            UPDATE faq_entries SET is_active = %s, updated_at = now()
            WHERE id = %s
            RETURNING id, question, answer, level, process_id, step_id, embedding, is_active
            """,
            (bool(active), faq_id),
        ).fetchone()
        return self._faq_dict(row, self._FAQ_KEYS) if row else None

    def search_faq(
        self, query_vec: np.ndarray, limit: int = 5, level: str | None = None
    ) -> list[dict]:
        vec = np.asarray(query_vec, dtype=np.float32)
        rows = self._conn.execute(
            """
            SELECT id, question, answer, level, process_id, step_id, is_active,
                   1 - (embedding <=> %s) AS similarity
            FROM faq_entries
            WHERE is_active AND embedding IS NOT NULL
              AND (%s::text IS NULL OR level = %s::text)
            ORDER BY embedding <=> %s
            LIMIT %s
            """,
            (vec, level, level, vec, limit),
        ).fetchall()
        keys = [
            "id", "question", "answer", "level", "process_id", "step_id", "is_active",
            "similarity",
        ]
        return [dict(zip(keys, row)) for row in rows]

    def stats(self) -> dict[str, int]:
        row = self._conn.execute(
            """
            SELECT (SELECT count(*) FROM processes),
                   (SELECT count(*) FROM steps),
                   (SELECT count(*) FROM chunks),
                   (SELECT count(*) FROM images),
                   (SELECT count(*) FROM processes WHERE embedding IS NOT NULL),
                   (SELECT count(*) FROM chunks WHERE embedding IS NOT NULL)
            """
        ).fetchone()
        assert row is not None
        return {
            "processes": row[0], "steps": row[1], "chunks": row[2], "images": row[3],
            "process_embeddings": row[4], "chunk_embeddings": row[5],
        }
