"""Локальные эмбеддинги на Qwen3-Embedding-0.6B (веса из кэша HuggingFace)."""

from __future__ import annotations

import logging
import os
import threading
from collections import OrderedDict
from pathlib import Path

import numpy as np

from rag1c.config import Settings

log = logging.getLogger(__name__)


class Embedder:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._model = None
        self._model_lock = threading.Lock()
        self.model_name = settings.embedding_model
        self._encode_slots = threading.BoundedSemaphore(
            max(1, int(settings.embedding_max_concurrency))
        )
        self._query_cache: OrderedDict[str, np.ndarray] = OrderedDict()
        self._query_cache_limit = max(0, int(settings.embedding_query_cache_size))
        self._query_cache_lock = threading.Lock()

    # ---------- инфо о модели ----------

    def revision(self) -> str | None:
        """Commit-хеш снапшота модели в кэше HF (для колонки model_revision)."""
        slug = "models--" + self.model_name.replace("/", "--")
        hf_home = os.environ.get("HF_HOME")
        base = Path(hf_home) if hf_home else Path.home() / ".cache" / "huggingface"
        ref = base / "hub" / slug / "refs" / "main"
        try:
            return ref.read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    # ---------- загрузка ----------

    @property
    def model(self):
        if self._model is None:
            with self._model_lock:
                if self._model is None:
                    import torch
                    from sentence_transformers import SentenceTransformer

                    dtype = getattr(torch, self._settings.embedding_dtype, torch.float32)
                    log.info("Загрузка модели эмбеддингов %s (dtype=%s)", self.model_name, dtype)
                    kwargs: dict[str, object] = {"model_kwargs": {"dtype": dtype}}
                    if self._settings.embedding_device:
                        kwargs["device"] = self._settings.embedding_device
                    model = SentenceTransformer(self.model_name, **kwargs)
                    dim = model.get_sentence_embedding_dimension()
                    if dim != self._settings.embedding_dim:
                        raise RuntimeError(
                            f"Размерность модели {self.model_name} = {dim}, "
                            f"а по настройкам ожидается {self._settings.embedding_dim}"
                        )
                    self._model = model
        return self._model

    @property
    def dimension(self) -> int:
        return self._settings.embedding_dim

    # ---------- кодирование ----------

    def _encode(self, texts: list[str], *, query: bool) -> np.ndarray:
        """Единственная точка вызова model.encode: глобальный лимит параллельности."""
        with self._encode_slots:
            model = self.model
            if query:
                vecs = model.encode(
                    texts,
                    normalize_embeddings=True,
                    show_progress_bar=False,
                )
            else:
                vecs = model.encode(
                    texts,
                    batch_size=self._settings.embedding_batch_size,
                    normalize_embeddings=True,
                    show_progress_bar=False,
                )
        return np.asarray(vecs, dtype=np.float32)

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dimension), dtype=np.float32)
        return self._encode(texts, query=False)

    def embed_query(self, text: str) -> np.ndarray:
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
            arr = self._encode(prefixed, query=True)
            for text, vector in zip(missing, arr):
                computed[text] = vector
            self._cache_put([(text, computed[text]) for text in missing])

        result = [
            cached[text] if text in cached else computed[text]
            for text in texts
        ]
        return np.asarray(result, dtype=np.float32)

    def warmup(self) -> None:
        """Загрузить модель в память и прогнать короткий запрос (прогрев при старте)."""
        log.info("Прогрев модели эмбеддингов %s", self.model_name)
        self.embed_queries(["прогрев модели"])


_EMBEDDER: Embedder | None = None
_EMBEDDER_KEY: tuple[str, str, str] | None = None
_EMBEDDER_LOCK = threading.Lock()


def get_embedder(settings: Settings) -> Embedder:
    """Общий на процесс `Embedder`: модель загружается в память один раз.

    Ключ кэша — параметры модели (имя, устройство, dtype), а не объект `Settings`,
    поэтому копии настроек не перезагружают модель (это грозило нехваткой памяти).
    """
    global _EMBEDDER, _EMBEDDER_KEY
    key = (settings.embedding_model, settings.embedding_device or "", settings.embedding_dtype)
    with _EMBEDDER_LOCK:
        if _EMBEDDER is None or _EMBEDDER_KEY != key:
            _EMBEDDER = None  # освободить прежнюю модель до загрузки новой
            _EMBEDDER = Embedder(settings)
            _EMBEDDER_KEY = key
        return _EMBEDDER


def warmup_embeddings(settings: Settings | None = None) -> Embedder:
    """Прогреть модель эмбеддингов при старте приложения (чтобы первый запрос не ждал загрузку)."""
    embedder = get_embedder(settings or Settings())
    embedder.warmup()
    return embedder
