"""Executor: выполняет поиск по `SearchPlan` и объединяет результаты retrieval.

Обычный Python-код: LLM здесь не используется. Поиск ограничивается процессом
(`plan.process_id`), если он определён; результаты из других процессов в выдачу не попадают.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent import tracing
from agent.paths import safe_path
from agent.schemas import Attachment, SearchPlan
from rag1c.config import PROJECT_ROOT, Settings
from rag1c.retrieval import (
    RetrievalResult,
    RetrievedChunk,
    RetrievedImage,
    RetrievedProcess,
    RetrievedStep,
    SourceFile,
    retrieve,
    retrieve_many,
)

log = logging.getLogger(__name__)

# функция поиска: сигнатура совместима с rag1c.retrieval.retrieve
RetrievalCall = Callable[..., RetrievalResult]


@dataclass
class ExecutionResult:
    """Объединённый результат выполнения всех поисковых запросов плана."""

    depth: str
    process_id: int | None
    queries: list[str] = field(default_factory=list)
    status: str = "not_found"  # "success" | "not_found"
    processes: list[RetrievedProcess] = field(default_factory=list)
    chunks: list[RetrievedChunk] = field(default_factory=list)
    steps: list[RetrievedStep] = field(default_factory=list)
    images: list[RetrievedImage] = field(default_factory=list)
    source_files: list[SourceFile] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)

    def has_materials(self) -> bool:
        return bool(self.processes or self.chunks or self.steps)


async def execute_plan(
    plan: SearchPlan,
    *,
    settings: Settings,
    retrieval: RetrievalCall = retrieve,
    limit: int | None = None,
) -> ExecutionResult:
    """Выполнить каждый запрос плана через retrieval и объединить результаты.

    Поиск идёт в отдельном потоке, чтобы не блокировать event loop. Когда используется
    штатный `retrieve`, все запросы плана выполняются одной пачкой (`retrieve_many`): один батч
    эмбеддингов и одно соединение с БД. Если `retrieval` подменён (тесты) — запросы идут по очереди.
    Технические ошибки поиска (RetrievalError) не перехватываются и пробрасываются выше.
    """
    result = ExecutionResult(depth=plan.depth, process_id=plan.process_id, queries=list(plan.queries))
    with tracing.span(
        "executor",
        input={
            "depth": plan.depth,
            "process_id": plan.process_id,
            "queries": list(plan.queries),
        },
    ) as node:
        if not plan.queries:
            result.messages.append("Поисковые запросы не заданы — искать нечего.")
            node.update(output=_execution_summary(result))
            return result

        for query, partial in await _run_queries(plan, settings=settings, retrieval=retrieval, limit=limit):
            log.info(
                "Executor: запрос %r (depth=%s, process_id=%s) -> %s",
                query, plan.depth, plan.process_id, partial.status,
            )
            _merge_result(result, partial)

        _sort_result(result)
        result.status = "success" if result.has_materials() else "not_found"
        if result.status == "not_found" and not result.messages:
            result.messages.append("По вашему запросу в документации ничего не найдено.")
        node.update(output=_execution_summary(result))
        return result


def _execution_summary(result: ExecutionResult) -> dict[str, Any]:
    """Краткий итог поиска для трассировки (без полных текстов шагов и чанков)."""
    return {
        "status": result.status,
        "processes": [
            {"id": p.id, "title": p.title, "similarity": round(p.similarity, 4)}
            for p in result.processes[:5]
        ],
        "steps": [
            {
                "id": s.id,
                "process_id": s.process_id,
                "order_number": s.order_number,
                "title": s.title,
                "similarity": round(s.similarity or 0.0, 4),
            }
            for s in result.steps[:10]
        ],
        "chunks": len(result.chunks),
        "images": len(result.images),
        "source_files": [f.source_file_name for f in result.source_files],
        "messages": list(result.messages),
    }


def _retrieval_summary(partial: RetrievalResult) -> dict[str, Any]:
    """Краткий итог одного поискового запроса для трассировки."""
    return {
        "status": partial.status,
        "processes": [
            {"id": p.id, "title": p.title, "similarity": round(p.similarity, 4)}
            for p in partial.processes[:5]
        ],
        "steps": [
            {
                "id": s.id,
                "order_number": s.order_number,
                "title": s.title,
                "similarity": round(s.similarity or 0.0, 4),
            }
            for s in partial.steps[:10]
        ],
        "chunks": len(partial.chunks),
        "images": len(partial.images),
        "source_files": [f.source_file_name for f in partial.source_files],
        "message": partial.message,
    }


async def _run_queries(
    plan: SearchPlan,
    *,
    settings: Settings,
    retrieval: RetrievalCall,
    limit: int | None,
) -> list[tuple[str, RetrievalResult]]:
    """Выполнить поиск по всем запросам плана.

    Штатный путь (`retrieval` — сама `retrieve`): один батч эмбеддингов и одно соединение
    с БД на все запросы (`retrieve_many`). Если подменён `retrieval` (тесты), зовём его
    по одному запросу — так работают заглушки.
    """
    if retrieval is retrieve:
        with tracing.span(
            "retrieval_batch",
            input={
                "queries": list(plan.queries),
                "depth": plan.depth,
                "process_id": plan.process_id,
            },
        ) as node:
            partials = await asyncio.to_thread(
                retrieve_many,
                plan.queries,
                plan.depth,
                limit=limit,
                process_id=plan.process_id,
                settings=settings,
            )
            for query, partial in zip(plan.queries, partials):
                with tracing.span(
                    f"retrieval: {query}",
                    type="tool",
                    input={"query": query, "depth": plan.depth, "process_id": plan.process_id},
                ) as query_node:
                    query_node.update(output=_retrieval_summary(partial))
            node.update(output={"results": [_retrieval_summary(p) for p in partials]})
        return list(zip(plan.queries, partials))

    results: list[tuple[str, RetrievalResult]] = []
    for query in plan.queries:
        with tracing.span(
            f"retrieval: {query}",
            type="tool",
            input={"query": query, "depth": plan.depth, "process_id": plan.process_id},
        ) as query_node:
            partial = await asyncio.to_thread(
                retrieval,
                query,
                plan.depth,
                limit=limit,
                process_id=plan.process_id,
                settings=settings,
            )
            query_node.update(output=_retrieval_summary(partial))
        results.append((query, partial))
    return results


def _merge_result(target: ExecutionResult, partial: RetrievalResult) -> None:
    """Влить один результат retrieval в общий, убрав дубликаты по идентификаторам."""
    if partial.message:
        target.messages.append(partial.message)

    for process in partial.processes:
        if not _in_scope(process.id, target.process_id):
            continue
        existing = _find(target.processes, process.id)
        if existing is None:
            target.processes.append(process)
        elif process.similarity > existing.similarity:
            target.processes.remove(existing)
            target.processes.append(process)

    for chunk in partial.chunks:
        if not _in_scope(chunk.process_id, target.process_id):
            continue
        existing_chunk = _find(target.chunks, chunk.id)
        if existing_chunk is None:
            target.chunks.append(chunk)
        elif chunk.similarity > existing_chunk.similarity:
            existing_chunk.similarity = chunk.similarity

    for step in partial.steps:
        if not _in_scope(step.process_id, target.process_id):
            continue
        existing_step = _find(target.steps, step.id)
        if existing_step is None:
            target.steps.append(step)
            continue
        similarity = max(existing_step.similarity or 0.0, step.similarity or 0.0) or None
        content = existing_step.content or step.content
        target.steps.remove(existing_step)
        existing_step.similarity = similarity
        existing_step.content = content
        target.steps.append(existing_step)

    step_ids = {step.id for step in target.steps}
    for image in partial.images:
        if image.step_id not in step_ids:
            continue
        if _find(target.images, image.id) is None:
            target.images.append(image)

    for source in partial.source_files:
        if not _in_scope(source.process_id, target.process_id):
            continue
        if not any(
            (f.process_id, f.source_file_path) == (source.process_id, source.source_file_path)
            for f in target.source_files
        ):
            target.source_files.append(source)


def _in_scope(process_id: int, scoped_process_id: int | None) -> bool:
    return scoped_process_id is None or process_id == scoped_process_id


def _find(items: list[Any], item_id: int) -> Any | None:
    for item in items:
        if item.id == item_id:
            return item
    return None


def _sort_result(result: ExecutionResult) -> None:
    result.processes.sort(key=lambda p: -p.similarity)
    result.chunks.sort(key=lambda c: -c.similarity)
    result.steps.sort(key=lambda s: (s.process_id, s.order_number))
    result.images.sort(key=lambda i: (i.step_id, i.order_number))
    result.source_files.sort(key=lambda f: f.process_id)


# ---------- представление результатов для LLM и backend ----------


def format_retrieved_materials(execution: ExecutionResult) -> str:
    """Собрать текст «Найденные материалы» для второго вызова LLM."""
    sections: list[str] = []
    process_titles = {p.id: p.title for p in execution.processes}

    if execution.processes:
        lines = ["Процессы:"]
        for process in execution.processes:
            description = f" — {process.description}" if process.description else ""
            lines.append(f"- «{process.title}»{description} (документ: {process.source_file_name})")
        sections.append("\n".join(lines))

    step_images: dict[int, list[int]] = {}
    for image in execution.images:
        step_images.setdefault(image.step_id, []).append(image.id)

    if execution.steps:
        lines = ["Шаги:"]
        for step in execution.steps:
            process_title = process_titles.get(step.process_id, "процесс")
            body = step.content or step.short_description or ""
            images_note = ""
            ids = step_images.get(step.id)
            if ids:
                images_note = " [иллюстрации шага: " + ", ".join(f"image_id={i}" for i in ids) + "]"
            lines.append(
                f"- Процесс «{process_title}», шаг {step.order_number}. «{step.title}»: {body}{images_note}"
            )
        sections.append("\n".join(lines))

    # Чанки — это размеченные куски текста шагов: если полный текст шага уже в промпте,
    # его чанки не добавляем (иначе один и тот же текст уходит в LLM дважды).
    steps_with_content = {step.id for step in execution.steps if step.content}
    chunks = [chunk for chunk in execution.chunks if chunk.step_id not in steps_with_content]
    if chunks:
        lines = ["Фрагменты документации:"]
        lines.extend(f"- {chunk.content}" for chunk in chunks)
        sections.append("\n".join(lines))

    if execution.images:
        steps_by_id = {step.id: step for step in execution.steps}
        lines = ["Доступные изображения (image_id → принадлежность и описание):"]
        for image in execution.images:
            step = steps_by_id.get(image.step_id)
            process_title = process_titles.get(step.process_id, "процесс") if step else "процесс"
            step_order = step.order_number if step else "?"
            step_title = step.title if step else ""
            description = image.caption or image.description or "без описания"
            highlights = f" · красной рамкой выделено: {image.highlights}" if image.highlights else ""
            lines.append(
                f"- image_id={image.id} · процесс «{process_title}», шаг {step_order}. «{step_title}»"
                f" · порядок в шаге {image.order_number} · {description}{highlights}"
            )
        sections.append("\n".join(lines))

    if execution.source_files:
        files = ", ".join(f.source_file_name for f in execution.source_files)
        sections.append(f"Исходные документы: {files}")

    return "\n\n".join(sections) if sections else "Материалы не найдены."


def select_step_images(execution: ExecutionResult, max_steps: int) -> list[RetrievedImage]:
    """Иллюстрации к самым релевантным шагам.

    Лимит — на число шагов, а не на число картинок: у выбранных шагов берутся все их
    иллюстрации (шаг не обрезается посередине). Шаги выбираются по убыванию similarity.
    """
    if max_steps <= 0:
        return []
    ranked = sorted(
        execution.steps,
        key=lambda step: (-(step.similarity or 0.0), step.process_id, step.order_number),
    )[:max_steps]
    rank = {step.id: index for index, step in enumerate(ranked)}
    selected = [image for image in execution.images if image.step_id in rank]
    selected.sort(key=lambda image: (rank[image.step_id], image.order_number))
    return selected


def build_attachments(
    execution: ExecutionResult,
    *,
    max_image_steps: int,
    max_source_files: int,
    settings: Settings | None = None,
) -> list[Attachment]:
    """Вложения для backend'а: абсолютные пути к картинкам и исходным документам.

    Картинки: все иллюстрации не более чем `max_image_steps` шагов (самые релевантные).
    В БД пути хранятся относительными: иллюстрации — от корня проекта,
    исходные документы — от каталога документации (`settings.docs_dir`).
    """
    settings = settings or Settings()
    attachments: list[Attachment] = []
    for image in select_step_images(execution, max_image_steps):
        resolved = _absolute_path(
            image.image_path, PROJECT_ROOT,
            suffixes={".png", ".jpg", ".jpeg", ".webp", ".gif"},
        )
        if resolved is None:
            continue
        attachments.append(
            Attachment(
                type="image",
                path=str(resolved),
                description=image.caption or image.description,
            )
        )
    for source in execution.source_files[: max(0, max_source_files)]:
        resolved = _absolute_path(
            source.source_file_path, Path(settings.docs_dir), suffixes={".docx", ".pdf"}
        )
        if resolved is None:
            continue
        attachments.append(
            Attachment(
                type="file",
                path=str(resolved),
                description=source.source_file_name,
            )
        )
    return attachments


def _absolute_path(path_value: str, base: Path, *, suffixes: set[str] | None = None) -> Path | None:
    return safe_path(base, path_value, suffixes=suffixes, must_exist=False)


def compose_not_found_message() -> str:
    """Понятное сообщение, когда поиск по документации ничего не нашёл."""
    return (
        "К сожалению, в документации не удалось найти информацию по вашему вопросу. "
        "Уточните формулировку или название операции в 1С."
    )
