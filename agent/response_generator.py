"""LLM №2: формирование текста ответа пользователю."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from agent import tracing
from agent.analyzer import format_history, load_json_object
from agent.errors import AgentLLMError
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


@dataclass(frozen=True)
class AnswerResult:
    """Ответ LLM №2: найден ли ответ в документации и текст ответа пользователю."""

    found: bool
    text: str


async def generate_answer(
    message: str,
    history: Sequence[Message],
    plan: SearchPlan,
    execution: ExecutionResult,
    *,
    llm: LLMClient,
) -> AnswerResult:
    """Ответ по найденным материалам документации."""
    instruction = DEPTH_INSTRUCTIONS.get(plan.depth, DEPTH_INSTRUCTIONS["step"])
    system = ANSWER_SYSTEM.format(instruction=instruction)
    materials = format_retrieved_materials(execution)
    user = ANSWER_USER_TEMPLATE.format(
        history=format_history(history),
        message=message,
        depth=plan.depth,
        materials=materials,
    )
    with tracing.span(
        "response_generator",
        input={
            "message": message,
            "depth": plan.depth,
            "history": [m.model_dump() for m in history],
            "materials_chars": len(materials),
            "steps": len(execution.steps),
            "chunks": len(execution.chunks),
            "processes": len(execution.processes),
        },
    ) as node:
        raw = await llm.complete_json(system, user)
        answer = parse_answer(raw)
        node.update(output={"found": answer.found, "answer": answer.text})
        return answer


def parse_answer(raw_text: str) -> AnswerResult:
    """Разобрать JSON-ответ LLM: `{"found": bool, "answer": "..."}`."""
    payload = load_json_object(raw_text)
    found = payload.get("found")
    if not isinstance(found, bool):
        raise AgentLLMError("В ответе LLM нет булева поля found")
    text = str(payload.get("answer") or "").strip()
    if not text:
        if found:
            raise AgentLLMError("LLM не вернула текст ответа")
        text = DEFAULT_NOT_FOUND_ANSWER
    return AnswerResult(found=found, text=text)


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
    with tracing.span(
        "smalltalk",
        input={"message": message, "history": [m.model_dump() for m in history]},
    ) as node:
        answer = await llm.complete(SMALLTALK_SYSTEM, user)
        node.update(output={"answer": answer})
        return answer
