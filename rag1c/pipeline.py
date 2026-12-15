"""Оркестрация: извлечение DOCX → смысловой чанкинг → эмбеддинги → PostgreSQL."""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from rag1c.chunking import chunk_step
from rag1c.config import PROJECT_ROOT, Settings
from rag1c.embeddings import Embedder, get_embedder
from rag1c.extract import ExtractionError, extract_process
from rag1c.store import ChunkPayload, ImagePayload, KnowledgeStore, StepPayload

log = logging.getLogger(__name__)


@dataclass
class IndexStats:
    documents_found: int = 0
    processed: int = 0
    skipped: int = 0
    failed: int = 0
    processes: int = 0
    steps: int = 0
    chunks: int = 0
    images: int = 0
    errors: list[str] = field(default_factory=list)


def discover_documents(settings: Settings, name_filter: str | None = None) -> list[Path]:
    docs_dir = Path(settings.docs_dir)
    if not docs_dir.exists():
        raise FileNotFoundError(f"Каталог документации не найден: {docs_dir}")
    files = sorted(
        p for p in docs_dir.rglob("*.docx")
        if p.is_file() and not p.name.startswith("~$")
    )
    if name_filter:
        needle = name_filter.lower()
        files = [p for p in files if needle in str(p.relative_to(docs_dir)).lower()]
    return files


def _image_rel_path(settings: Settings, slug: str, filename: str) -> tuple[Path, str]:
    abs_path = Path(settings.images_dir) / slug / filename
    try:
        rel = abs_path.resolve().relative_to(PROJECT_ROOT.resolve()).as_posix()
    except ValueError:
        rel = abs_path.as_posix()
    return abs_path, rel


def _check_embedding_model(store: KnowledgeStore, embedder: Embedder, settings: Settings,
                           force_all: bool) -> None:
    meta = store.get_embedding_meta()
    if meta is None:
        return
    rev = embedder.revision()
    same = (
        meta["model_name"] == embedder.model_name
        and meta["dimension"] == settings.embedding_dim
        and (meta["model_revision"] in (None, rev) or rev is None)
    )
    if not same and not force_all:
        raise RuntimeError(
            "Эмбеддинги в БД созданы другой моделью: "
            f"{meta['model_name']} (revision={meta['model_revision']}, dim={meta['dimension']}); "
            f"текущая модель: {embedder.model_name} (revision={rev}, dim={settings.embedding_dim}). "
            "Пересоздайте эмбеддинги: python main.py index --all --force"
        )


def index_documents(
    settings: Settings,
    name_filter: str | None = None,
    force: bool = False,
    embedder: Embedder | None = None,
) -> IndexStats:
    embedder = embedder or get_embedder(settings)
    files = discover_documents(settings, name_filter)
    stats = IndexStats(documents_found=len(files))
    log.info("Найдено документов: %d (фильтр: %s)", len(files), name_filter or "нет")

    docs_root = Path(settings.docs_dir)
    images_root = Path(settings.images_dir)
    images_root.mkdir(parents=True, exist_ok=True)

    with KnowledgeStore(settings) as store:
        store.apply_migrations()
        force_all = force and name_filter is None
        _check_embedding_model(store, embedder, settings, force_all)

        for path in files:
            rel_name = path.relative_to(docs_root).as_posix()
            log.info("=== Обработка: %s", rel_name)
            try:
                process = extract_process(path, docs_root=docs_root)
            except ExtractionError as exc:
                stats.failed += 1
                stats.errors.append(str(exc))
                log.error("Ошибка разбора: %s", exc)
                continue

            existing_hash = store.get_process_hash(process.source_file_path)
            if existing_hash == process.content_hash and not force:
                stats.skipped += 1
                log.info("Без изменений (hash %s), пропуск: %s", process.content_hash, rel_name)
                continue

            # картинки: старая папка документа удаляется, файлы сохраняются в исходном порядке
            slug = process.slug
            doc_images_dir = images_root / slug
            if doc_images_dir.exists():
                shutil.rmtree(doc_images_dir)
            doc_images_dir.mkdir(parents=True, exist_ok=True)

            step_payloads: list[StepPayload] = []
            chunk_texts: list[str] = []
            chunk_owner: list[tuple[int, int]] = []

            for step in process.steps:
                for warn in step.warnings:
                    log.warning("%s / шаг %d: %s", rel_name, step.order_number, warn)

                images: list[ImagePayload] = []
                for img in step.images:
                    filename = f"step_{step.order_number:02d}_{img.order_number}.{img.ext}"
                    abs_path, rel_path = _image_rel_path(settings, slug, filename)
                    abs_path.write_bytes(img.blob)
                    images.append(
                        ImagePayload(
                            order_number=img.order_number,
                            image_path=rel_path,
                            description=img.description,
                            caption=img.caption,
                            highlights=img.highlights,
                        )
                    )

                drafts = chunk_step(process.title, step, embedder, settings)
                step_index = len(step_payloads)
                for d in drafts:
                    chunk_texts.append(d.content)
                    chunk_owner.append((step_index, d.order_number))

                step_payloads.append(
                    StepPayload(
                        order_number=step.order_number,
                        title=step.title,
                        short_description=step.short_description,
                        content=step.content,
                        chunks=[],  # заполняется после эмбеддингов
                        images=images,
                        warnings=list(step.warnings),
                    )
                )
                log.info(
                    "  Шаг %d «%s»: действий=%d, данных=%d, изображений=%d, чанков=%d",
                    step.order_number, step.title, len(step.actions), len(step.data),
                    len(images), len(drafts),
                )

            log.info("Эмбеддинги: чанков=%d, процесс=1 (модель %s)", len(chunk_texts), embedder.model_name)
            chunk_vectors = embedder.embed_documents(chunk_texts)
            process_vector = embedder.embed_documents(
                [_process_text(process.title, process.description)]
            )[0]

            by_step: dict[int, list[ChunkPayload]] = {}
            for text, vec, (step_index, order_number) in zip(chunk_texts, chunk_vectors, chunk_owner):
                by_step.setdefault(step_index, []).append(
                    ChunkPayload(order_number=order_number, content=text, embedding=vec)
                )
            for idx, payload in enumerate(step_payloads):
                payload.chunks = by_step.get(idx, [])

            counts = store.save_process(process, process_vector, step_payloads)
            stats.processed += 1
            stats.processes += counts["processes"]
            stats.steps += counts["steps"]
            stats.chunks += counts["chunks"]
            stats.images += counts["images"]
            log.info(
                "Сохранено: процессов=%d, шагов=%d, чанков=%d, изображений=%d",
                counts["processes"], counts["steps"], counts["chunks"], counts["images"],
            )

        store.set_embedding_meta(
            embedder.model_name, embedder.revision(), settings.embedding_dim,
            settings.query_instruction,
        )
        total = store.stats()
        log.info("Итого в БД: %s", total)

    return stats


def _process_text(title: str, description: str) -> str:
    if description:
        return f"{title}\n{description}"
    return title
