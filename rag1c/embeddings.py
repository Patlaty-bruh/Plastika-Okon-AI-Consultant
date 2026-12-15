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
        vec = self.model.encode(
            [self._settings.query_instruction + text],
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        return np.asarray(vec[0], dtype=np.float32)


_EMBEDDER: Embedder | None = None


def get_embedder(settings: Settings) -> Embedder:
    global _EMBEDDER
    if _EMBEDDER is None or _EMBEDDER._settings is not settings:  # noqa: SLF001
        _EMBEDDER = Embedder(settings)
    return _EMBEDDER
