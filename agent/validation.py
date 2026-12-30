"""Валидация структурированного ответа LLM №2 (`AgentResponse`).

Проверяет схему, существование и принадлежность изображений результатам текущего RAG-поиска,
отсутствие дублей и пустых текстовых блоков, допустимую длину текста.
Невалидные изображения выбрасываются (нельзя отправлять пользователю несуществующие файлы).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from agent.errors import AgentLLMError
from agent.executor import ExecutionResult, _absolute_path
from agent.schemas import AgentResponse, ContentBlock, ImageBlock, TextBlock
from rag1c.config import PROJECT_ROOT, Settings

log = logging.getLogger(__name__)

MAX_TEXT_BLOCK_CHARS = 4000
MAX_BLOCKS = 20


@dataclass(frozen=True)
class ImageInfo:
    """Изображение из результатов RAG-поиска (кандидат для ответа)."""

    id: int
    step_id: int
    process_id: int
    step_order: int
    step_title: str
    order_number: int
    path: str
    description: str | None


def build_allowed_images(execution: ExecutionResult, settings: Settings | None = None) -> dict[int, ImageInfo]:
    """Карта допустимых image_id → метаданные (с абсолютными путями) из результатов поиска."""
    settings = settings or Settings()
    steps = {step.id: step for step in execution.steps}
    allowed: dict[int, ImageInfo] = {}
    for image in execution.images:
        step = steps.get(image.step_id)
        if step is None:
            continue
        allowed[image.id] = ImageInfo(
            id=image.id,
            step_id=image.step_id,
            process_id=step.process_id,
            step_order=step.order_number,
            step_title=step.title,
            order_number=image.order_number,
            path=str(_absolute_path(image.image_path, PROJECT_ROOT, suffixes={".png", ".jpg", ".jpeg", ".webp", ".gif"}) or ""),
            description=image.caption or image.description,
        )
    return allowed


def allowed_process_ids(execution: ExecutionResult) -> set[int]:
    ids = {process.id for process in execution.processes}
    ids.update(step.process_id for step in execution.steps)
    ids.update(chunk.process_id for chunk in execution.chunks)
    return ids


def allowed_step_ids(execution: ExecutionResult) -> set[int]:
    return {step.id for step in execution.steps}


def validate_agent_response(
    response: AgentResponse,
    allowed_images: dict[int, ImageInfo],
    *,
    process_ids: set[int] | None = None,
    step_ids: set[int] | None = None,
) -> AgentResponse:
    """Проверить ответ LLM и вернуть безопасный вариант (невалидные изображения убраны)."""
    if len(response.content) > MAX_BLOCKS:
        raise AgentLLMError(f"Слишком много блоков ответа: {len(response.content)} > {MAX_BLOCKS}")

    cleaned: list[ContentBlock] = []
    seen_images: set[int] = set()
    dropped = 0

    for block in response.content:
        if isinstance(block, TextBlock):
            text = block.content.strip()
            if not text:
                raise AgentLLMError("LLM вернула пустой текстовый блок")
            if len(text) > MAX_TEXT_BLOCK_CHARS:
                raise AgentLLMError(
                    f"Текстовый блок слишком длинный: {len(text)} > {MAX_TEXT_BLOCK_CHARS}"
                )
            cleaned.append(TextBlock(content=text))
            continue
        if isinstance(block, ImageBlock):
            info = allowed_images.get(block.image_id)
            if info is None:
                log.warning("Ответ LLM: image_id=%s отсутствует в результатах поиска — пропускаю", block.image_id)
                dropped += 1
                continue
            if info.id in seen_images:
                log.warning("Ответ LLM: image_id=%s повторяется — пропускаю", block.image_id)
                dropped += 1
                continue
            if process_ids is not None and info.process_id not in process_ids:
                log.warning(
                    "Ответ LLM: image_id=%s относится к процессу %s вне результатов поиска — пропускаю",
                    block.image_id, info.process_id,
                )
                dropped += 1
                continue
            if step_ids is not None and info.step_id not in step_ids:
                log.warning(
                    "Ответ LLM: image_id=%s относится к шагу %s вне результатов поиска — пропускаю",
                    block.image_id, info.step_id,
                )
                dropped += 1
                continue
            seen_images.add(info.id)
            cleaned.append(ImageBlock(image_id=info.id))
            continue
        raise AgentLLMError(f"Неизвестный тип блока ответа: {type(block).__name__}")

    if response.status == "success" and not cleaned:
        raise AgentLLMError("LLM не вернула ни одного валидного блока ответа")

    options: list[str] = []
    if response.status in ("clarification", "success"):
        seen: set[str] = set()
        for raw_option in response.options or []:
            if not isinstance(raw_option, str):
                continue
            option = " ".join(raw_option.split())
            if not option or len(option) > 80 or option.lower() in seen:
                continue
            seen.add(option.lower())
            options.append(option)
            if len(options) >= 10:
                break

    cleaned_response = AgentResponse(status=response.status, content=cleaned, options=options)
    if dropped:
        log.info("Валидатор ответа: отброшено невалидных блоков изображений: %d", dropped)
    return cleaned_response
