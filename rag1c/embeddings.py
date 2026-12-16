"""Локальные эмбеддинги на Qwen3-Embedding-0.6B (веса из кэша HuggingFace)."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import numpy as np

from rag1c.config import Settings

log = logging.getLogger(__name__)


class Embedder:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._model = None
        self.model_name = settings.embedding_model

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
            import torch
            from sentence_transformers import SentenceTransformer

            dtype = getattr(torch, self._settings.embedding_dtype, torch.float32)
            log.info("Загрузка модели эмбеддингов %s (dtype=%s)", self.model_name, dtype)
            kwargs: dict[str, object] = {"model_kwargs": {"dtype": dtype}}
            if self._settings.embedding_device:
                kwargs["device"] = self._settings.embedding_device
            self._model = SentenceTransformer(self.model_name, **kwargs)
            dim = self._model.get_sentence_embedding_dimension()
            if dim != self._settings.embedding_dim:
                raise RuntimeError(
                    f"Размерность модели {self.model_name} = {dim}, "
                    f"а по настройкам ожидается {self._settings.embedding_dim}"
                )
        return self._model

    @property
    def dimension(self) -> int:
        return self._settings.embedding_dim

    # ---------- кодирование ----------

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dimension), dtype=np.float32)
        vecs = self.model.encode(
            texts,
            batch_size=self._settings.embedding_batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return np.asarray(vecs, dtype=np.float32)

    def embed_query(self, text: str) -> np.ndarray:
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

    def warmup(self) -> None:
        """Загрузить модель в память и прогнать короткий запрос (прогрев при старте)."""
        log.info("Прогрев модели эмбеддингов %s", self.model_name)
        self.embed_queries(["прогрев модели"])


_EMBEDDER: Embedder | None = None
_EMBEDDER_KEY: tuple[str, str, str] | None = None


def get_embedder(settings: Settings) -> Embedder:
    """Общий на процесс `Embedder`: модель загружается в память один раз.

    Ключ кэша — параметры модели (имя, устройство, dtype), а не объект `Settings`,
    поэтому копии настроек не перезагружают модель (это грозило нехваткой памяти).
    """
    global _EMBEDDER, _EMBEDDER_KEY
    key = (settings.embedding_model, settings.embedding_device or "", settings.embedding_dtype)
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
