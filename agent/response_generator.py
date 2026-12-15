"""LLM №2: формирование текста ответа пользователю."""

from __future__ import annotations

from collections.abc import Sequence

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


async def generate_answer(
    message: str,
    history: Sequence[Message],
    plan: SearchPlan,
    execution: ExecutionResult,
    *,
    llm: LLMClient,
) -> str:
    """Ответ по найденным материалам документации."""
    instruction = DEPTH_INSTRUCTIONS.get(plan.depth, DEPTH_INSTRUCTIONS["step"])
    system = ANSWER_SYSTEM.format(instruction=instruction)
    user = ANSWER_USER_TEMPLATE.format(
        history=format_history(history),
        message=message,
        depth=plan.depth,
        materials=format_retrieved_materials(execution),
    )
    return await llm.complete(system, user)


async def generate_smalltalk_answer(
    message: str,
    history: Sequence[Message],
    *,
    llm: LLMClient,
) -> str:
    """Ответ без поиска по документации (RAG не требуется)."""
    user = SMALLTALK_USER_TEMPLATE.format(
        history=format_history(history),
        message=message,
    )
    return await llm.complete(SMALLTALK_SYSTEM, user)
