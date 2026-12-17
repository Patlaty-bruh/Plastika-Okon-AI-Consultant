"""LLM №2: потоковое формирование структурированного ответа пользователю."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence

from agent import tracing
from agent.analyzer import format_history
from agent.executor import ExecutionResult, format_retrieved_materials
from agent.llm import LLMClient
from agent.prompts import (
    ANSWER_SYSTEM,
    ANSWER_USER_TEMPLATE,
    DEPTH_INSTRUCTIONS,
    SMALLTALK_SYSTEM,
    SMALLTALK_USER_TEMPLATE,
)
from agent.schemas import Message, SearchPlan

DEFAULT_NOT_FOUND_ANSWER = (
    "К сожалению, в документации не удалось найти информацию по вашему вопросу. "
    "Уточните формулировку или название операции в 1С."
)

DEFAULT_CLARIFICATION_MESSAGE = "Уточните, пожалуйста, о каком процессе или операции в 1С идёт речь."


def build_answer_prompt(
    message: str,
    history: Sequence[Message],
    plan: SearchPlan,
    execution: ExecutionResult,
) -> tuple[str, str]:
    """Системный и пользовательский промпты для LLM №2."""
    instruction = DEPTH_INSTRUCTIONS.get(plan.depth, DEPTH_INSTRUCTIONS["step"])
    system = ANSWER_SYSTEM.format(instruction=instruction)
    materials = format_retrieved_materials(execution)
    user = ANSWER_USER_TEMPLATE.format(
        history=format_history(history),
        message=message,
        depth=plan.depth,
        materials=materials,
    )
    return system, user


async def stream_answer_text(
    message: str,
    history: Sequence[Message],
    plan: SearchPlan,
    execution: ExecutionResult,
    *,
    llm: LLMClient,
) -> AsyncIterator[str]:
    """Поток текста JSON-ответа LLM №2 (сырые куски по мере генерации)."""
    system, user = build_answer_prompt(message, history, plan, execution)
    materials_chars = len(user)
    with tracing.span(
        "response_generator",
        input={
            "message": message,
            "depth": plan.depth,
            "history": [m.model_dump() for m in history],
            "materials_chars": materials_chars,
            "steps": len(execution.steps),
            "chunks": len(execution.chunks),
            "processes": len(execution.processes),
            "images": len(execution.images),
        },
    ) as node:
        stream = getattr(llm, "stream_json", None)
        parts: list[str] = []
        if stream is not None:
            async for chunk in stream(system, user):
                if chunk:
                    parts.append(chunk)
                    yield chunk
        else:  # заглушки без потокового API — отдаём ответ одним куском
            raw = await llm.complete_json(system, user)
            parts.append(raw)
            yield raw
        node.update(output={"raw_chars": sum(len(part) for part in parts)})


async def generate_smalltalk_answer(
    message: str,
    history: Sequence[Message],
    *,
    llm: LLMClient,
) -> str:
    """Ответ на общий вопрос вне базы знаний (поиск не нужен)."""
    user = SMALLTALK_USER_TEMPLATE.format(
        history=format_history(history),
        message=message,
    )
    with tracing.span(
        "smalltalk",
        input={"message": message, "history": [m.model_dump() for m in history]},
    ) as node:
        answer = (await llm.complete(SMALLTALK_SYSTEM, user)).strip()
        node.update(output={"answer": answer})
        return answer
