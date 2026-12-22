from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def patch(rel: str, old: str, new: str) -> None:
    path = ROOT / rel
    text = path.read_text(encoding="utf-8")
    text = text.replace("\r\n", "\n")
    old = old.replace("\r\n", "\n")
    new = new.replace("\r\n", "\n")
    if new in text:
        print("SKIP", rel)
        return
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"PATCH FAIL {rel}: expected 1 match, got {count}\n{old[:200]}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    print("OK", rel)


# ---------- rag1c/config.py ----------
patch(
    "rag1c/config.py",
    '''    embedding_batch_size: int = 8
    query_instruction: str = QUERY_INSTRUCTION
''',
    '''    embedding_batch_size: int = 8
    query_instruction: str = QUERY_INSTRUCTION
    # Небольшой LRU-кэш embeddings запросов: один и тот же текст (FAQ → fallback в Agent)
    # не эмбеддится повторно; 0 — кэш выключен.
    embedding_query_cache_size: int = 256
''',
)
patch(
    "rag1c/config.py",
    '''    search_lexical_weight: float = 0.85

    log_level: str = "INFO"
''',
    '''    search_lexical_weight: float = 0.85

    # FAQ-маршрутизация до основного RAG-агента. Порог и запас неоднозначности
    # настраиваются по результатам тестирования на реальных вопросах.
    faq_enabled: bool = True
    faq_min_similarity: float = 0.65
    faq_ambiguity_margin: float = 0.03
    faq_search_limit: int = 5

    # Валидатор сообщений (мусор не должен доходить до embeddings/LLM).
    message_max_chars: int = 2000
    message_max_repeat_run: int = 8

    log_level: str = "INFO"
''',
)

# ---------- rag1c/embeddings.py ----------
patch(
    "rag1c/embeddings.py",
    '''import logging
import os
from pathlib import Path
''',
    '''import logging
import os
import threading
from collections import OrderedDict
from pathlib import Path
''',
)
patch(
    "rag1c/embeddings.py",
    '''        self._model = None
        self.model_name = settings.embedding_model
''',
    '''        self._model = None
        self.model_name = settings.embedding_model
        self._query_cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._query_cache_limit = max(0, int(settings.embedding_query_cache_size))
        self._query_cache_lock = threading.Lock()
''',
)
patch(
    "rag1c/embeddings.py",
    '''    def embed_query(self, text: str) -> np.ndarray:
        return self.embed_queries([text])[0]

    def embed_queries(self, texts: list[str]) -> np.ndarray:
        """Векторы нескольких запросов одним вызовом модели (батч вместо N вызовов)."""
        if not texts:
            return np.zeros((0, self.dimension), dtype=np.float32)
        prefixed = [self._settings.query_instruction + text for text in texts]
        vecs = self.model.encode(
            prefixed,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return np.asarray(vecs, dtype=np.float32)
''',
    '''    def embed_query(self, text: str) -> np.ndarray:
        return self.embed_queries([text])[0]

    def _cache_get(self, text: str) -> np.ndarray | None:
        if self._query_cache_limit <= 0:
            return None
        with self._query_cache_lock:
            vector = self._query_cache.get(text)
            if vector is not None:
                self._query_cache.move_to_end(text)
            return vector

    def _cache_put(self, items: list[tuple[str, np.ndarray]]) -> None:
        if self._query_cache_limit <= 0 or not items:
            return
        with self._query_cache_lock:
            for text, vector in items:
                self._query_cache[text] = vector
                self._query_cache.move_to_end(text)
                while len(self._query_cache) > self._query_cache_limit:
                    self._query_cache.popitem(last=False)

    def embed_queries(self, texts: list[str]) -> np.ndarray:
        """Векторы нескольких запросов одним вызовом модели (батч вместо N вызовов).

        Найденные в LRU-кэше запросы повторно не кодируются: это позволяет переиспользовать
        embedding исходного сообщения при переходе FAQ → основной Agent.
        """
        if not texts:
            return np.zeros((0, self.dimension), dtype=np.float32)

        cached: dict[str, np.ndarray] = {}
        missing: list[str] = []
        for text in texts:
            vector = cached.get(text)
            if vector is None:
                vector = self._cache_get(text)
            if vector is not None:
                cached[text] = vector
            elif text not in missing:
                missing.append(text)

        computed: dict[str, np.ndarray] = {}
        if missing:
            prefixed = [self._settings.query_instruction + text for text in missing]
            vecs = self.model.encode(
                prefixed,
                normalize_embeddings=True,
                show_progress_bar=False,
            )
            arr = np.asarray(vecs, dtype=np.float32)
            for text, vector in zip(missing, arr):
                computed[text] = vector
            self._cache_put([(text, computed[text]) for text in missing])

        result = [
            cached[text] if text in cached else computed[text]
            for text in texts
        ]
        return np.asarray(result, dtype=np.float32)
''',
)

# ---------- rag1c/store.py ----------
store_methods = '''
    # ---------- FAQ ----------

    @staticmethod
    def _faq_dict(row: tuple, keys: list[str]) -> dict:
        data = dict(zip(keys, row))
        embedding = data.get("embedding")
        if embedding is not None:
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

    def search_faq(self, query_vec: np.ndarray, limit: int = 5) -> list[dict]:
        vec = np.asarray(query_vec, dtype=np.float32)
        rows = self._conn.execute(
            """
            SELECT id, question, answer, level, process_id, step_id, is_active,
                   1 - (embedding <=> %s) AS similarity
            FROM faq_entries
            WHERE is_active AND embedding IS NOT NULL
            ORDER BY embedding <=> %s
            LIMIT %s
            """,
            (vec, vec, limit),
        ).fetchall()
        keys = [
            "id", "question", "answer", "level", "process_id", "step_id", "is_active",
            "similarity",
        ]
        return [dict(zip(keys, row)) for row in rows]

    def stats(self) -> dict[str, int]:'''

patch(
    "rag1c/store.py",
    '''    def stats(self) -> dict[str, int]:''',
    store_methods,
)

# ---------- agent/schemas.py ----------
patch(
    "agent/schemas.py",
    '''class AgentMetrics(BaseModel):''',
    '''class RoutingInfo(BaseModel):
    """Метаданные маршрутизации сообщения (до вызова основного Agent)."""

    request_id: str
    reason: Literal["invalid", "direct_response", "direct_agent", "faq", "agent_fallback"]
    validation_result: str = ""
    faq_id: int | None = None
    similarity: float | None = None
    agent_called: bool = False
    timings: dict[str, float] = Field(default_factory=dict)
    error: str | None = None


class AgentMetrics(BaseModel):''',
)
patch(
    "agent/schemas.py",
    '''    # структурированные кнопки-шаги: процесс + номер шага + подпись
    follow_up_steps: list[StepOption] = Field(default_factory=list)
    # структурированные кнопки-шаги: процесс + номер шага + подпись
    follow_up_steps: list[StepOption] = Field(default_factory=list)
    images: list[ImageAsset] = Field(default_factory=list)''',
    '''    # структурированные кнопки-шаги: процесс + номер шага + подпись
    follow_up_steps: list[StepOption] = Field(default_factory=list)
    images: list[ImageAsset] = Field(default_factory=list)''',
)
patch(
    "agent/schemas.py",
    '''    state: AgentState = Field(default_factory=AgentState)
    metrics: AgentMetrics | None = None

    def to_dict(self) -> dict[str, Any]:''',
    '''    state: AgentState = Field(default_factory=AgentState)
    metrics: AgentMetrics | None = None
    routing: RoutingInfo | None = None

    def to_dict(self) -> dict[str, Any]:''',
)

# ---------- agent/__init__.py ----------
patch(
    "agent/__init__.py",
    '''from agent.config import AgentSettings
from agent.errors import (''',
    '''from agent.config import AgentSettings
from agent.errors import (''',
)
patch(
    "agent/__init__.py",
    '''    ProcessRef,
    SearchPlan,''',
    '''    ProcessRef,
    RoutingInfo,
    SearchPlan,''',
)
patch(
    "agent/__init__.py",
    '''    "ProcessRef",
    "SearchPlan",''',
    '''    "ProcessRef",
    "RoutingInfo",
    "SearchPlan",''',
)

print("DONE")
