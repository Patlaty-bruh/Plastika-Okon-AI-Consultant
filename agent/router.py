"""Быстрая маршрутизация сообщений до основного RAG-агента.

Порядок:
  1. MessageValidator — отсекает пустой/слишком длинный/бессмысленный текст.
  2. IntentRules — готовые ответы (приветствия, благодарности) или сообщения,
     которые сразу передаются Agent (короткие продолжения диалога, «шаг 5»).
  3. FAQService — семантический поиск по FAQ с проверкой порога и неоднозначности.
  4. Fallback — передача исходного сообщения существующему Agent с историей и State.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from agent.faq import FAQService
from agent.schemas import (
    AgentMetrics,
    AgentResult,
    AgentState,
    RoutingInfo,
    TextBlock,
)
from agent.state import normalize_state
from rag1c.config import Settings

log = logging.getLogger(__name__)

RoutingReason = Literal["invalid", "direct_response", "direct_agent", "faq", "agent_fallback"]

INVALID_REPLY = (
    "Сообщение выглядит пустым или бессмысленным. "
    "Напишите вопрос по работе в 1С:ERP обычным текстом."
)
GREETING_REPLY = (
    "Здравствуйте! Я консультант по работе в 1С:ERP — помогу с вопросами по программе "
    "и внутренним инструкциям. Чем могу помочь?"
)
HOW_ARE_YOU_REPLY = "Всё отлично, спасибо! Готов помочь с вопросами по 1С:ERP."
THANKS_REPLY = "Пожалуйста! Если появятся ещё вопросы по 1С:ERP — обращайтесь."


# --------------------------------------------------------------------------- валидатор


@dataclass(frozen=True)
class ValidationResult:
    is_valid: bool
    reason: str  # "valid" | "empty" | "too_long" | "only_symbols" | "repetitive"


class MessageValidator:
    """Проверка, что сообщение не является очевидным мусором."""

    def __init__(self, *, max_chars: int = 2000, max_repeat_run: int = 8) -> None:
        self.max_chars = max(1, int(max_chars))
        self.max_repeat_run = max(2, int(max_repeat_run))

    def validate(self, text: str | None) -> ValidationResult:
        raw = text or ""
        if not raw.strip():
            return ValidationResult(False, "empty")
        if len(raw) > self.max_chars:
            return ValidationResult(False, "too_long")
        if not any(char.isalnum() for char in raw):
            return ValidationResult(False, "only_symbols")

        lower = raw.lower()
        # повтор одного и того же символа: «аааааааааа»
        if re.search(r"(.)\1{%d,}" % self.max_repeat_run, lower):
            return ValidationResult(False, "repetitive")

        compact = re.sub(r"\s+", "", lower)
        # повтор короткого фрагмента: «asdasdasdasd», «приветприветприветпривет»
        if len(compact) >= 8 and re.search(r"(.{2,30}?)\1{3,}", compact):
            return ValidationResult(False, "repetitive")

        words = re.findall(r"\w+", lower, re.UNICODE)
        if len(words) >= 5 and len(set(words)) == 1:
            return ValidationResult(False, "repetitive")
        if len(words) >= 8 and len(set(words)) / len(words) < 0.2:
            return ValidationResult(False, "repetitive")
        return ValidationResult(True, "valid")


# --------------------------------------------------------------------------- правила интентов


@dataclass(frozen=True)
class IntentDecision:
    kind: Literal["direct_response", "direct_agent", "none"]
    reply: str | None = None
    rule: str | None = None


_ORDINALS = (
    "первый|второй|третий|четвертый|четвёртый|пятый|шестой|седьмой|восьмой|"
    "девятый|десятый|одиннадцатый|двенадцатый|тринадцатый|четырнадцатый|"
    "пятнадцатый|шестнадцатый|семнадцатый|восемнадцатый|девятнадцатый|двадцатый"
)
_GREETING_PHRASES = (
    "привет", "приветик", "приветствую", "здравствуй", "здравствуйте",
    "здрасьте", "ку", "ку бро", "привет бро", "привет всем", "всем привет",
    "добрый день", "доброе утро", "добрый вечер", "доброй ночи", "hello", "hi",
)
_HOW_ARE_YOU_PHRASES = ("как дела", "как у тебя дела", "как настроение", "как ты")
_THANKS_PHRASES = (
    "спасибо", "благодарю", "спасибо большое", "большое спасибо",
    "спасибо за помощь", "благодарю за помощь",
)
_GREETING_RE = re.compile(
    r"^(привет|приветик|приветствую|здравствуй|здравствуйте|здрасьте|ку|"
    r"ку бро|привет бро|привет всем|всем привет|"
    r"добрый день|доброе утро|добрый вечер|доброй ночи|hello|hi)$"
)
_HOW_ARE_YOU_RE = re.compile(r"^(как дела|как у тебя дела|как настроение|как ты)$")
_THANKS_RE = re.compile(
    r"^(спасибо|благодарю|спасибо большое|большое спасибо|"
    r"спасибо за помощь|благодарю за помощь)$"
)
_SHORT_REPLY_RE = re.compile(r"^(да|нет|ага|угу|ок|окей|хорошо|понятно)$")
_CONTINUATION_RE = re.compile(
    r"^(подробнее|расскажи подробнее|продолжай|продолжи|"
    r"что дальше|а дальше|а как это сделать|как это сделать|а если|а если бы|"
    r"я имел в виду другое|я имела в виду другое|я имел в виду|я имела в виду)(\s+|$)"
)
_EXACT_FOLLOW_UP_RE = re.compile(r"^(расскажи|опиши|дальше)$")
_STEP_REF = rf"(?:шаг\s*\d+|(?:{_ORDINALS})\s+шаг|шаг\s+(?:{_ORDINALS}))"
_STEP_RE = re.compile(
    rf"^({_STEP_REF}|(?:подробнее|расскажи подробнее)\s+(?:про|о)\s+{_STEP_REF})$"
)


def _normalize_intent_text(text: str) -> str:
    normalized = text.lower().replace("ё", "е")
    normalized = re.sub(r"[^\w\s]", " ", normalized, flags=re.UNICODE)
    return re.sub(r"\s+", " ", normalized).strip()


def _osa_distance(a: str, b: str) -> int:
    """Расстояние Дамерау–Левенштейна (перестановка соседних букв = 1 ошибка)."""
    la, lb = len(a), len(b)
    prev2 = list(range(lb + 1))
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        prev2, prev = prev, cur
    return prev[lb]


def _matches_phrase_with_typo(normalized: str, phrases: tuple[str, ...]) -> bool:
    """Короткие фразы (привет/спасибо/как дела) с одной опечаткой или перестановкой."""
    if len(normalized) > 32 or len(normalized.split()) > 4:
        return False
    for phrase in phrases:
        if abs(len(normalized) - len(phrase)) <= 1 and _osa_distance(normalized, phrase) <= 1:
            return True
    return False


class IntentRules:
    """Простые правила без NLU: DIRECT_RESPONSE и DIRECT_AGENT."""

    def classify(self, text: str) -> IntentDecision:
        if _normalize_intent_text(text) == "":
            return IntentDecision("none")
        normalized = _normalize_intent_text(text)
        if _GREETING_RE.match(normalized) or _matches_phrase_with_typo(
            normalized, _GREETING_PHRASES
        ):
            return IntentDecision("direct_response", GREETING_REPLY, "greeting")
        if _HOW_ARE_YOU_RE.match(normalized) or _matches_phrase_with_typo(
            normalized, _HOW_ARE_YOU_PHRASES
        ):
            return IntentDecision("direct_response", HOW_ARE_YOU_REPLY, "how_are_you")
        if _THANKS_RE.match(normalized) or _matches_phrase_with_typo(
            normalized, _THANKS_PHRASES
        ):
            return IntentDecision("direct_response", THANKS_REPLY, "thanks")

        if _SHORT_REPLY_RE.match(normalized):
            return IntentDecision("direct_agent", rule="short_reply")
        if _CONTINUATION_RE.match(normalized) or _EXACT_FOLLOW_UP_RE.match(normalized):
            return IntentDecision("direct_agent", rule="continuation")
        if _STEP_RE.search(normalized):
            return IntentDecision("direct_agent", rule="step_reference")
        return IntentDecision("none")


# --------------------------------------------------------------------------- маршрутизатор


@dataclass
class RouterDecision:
    """Решение роутера: либо готовый результат, либо передача в существующий Agent."""

    reason: RoutingReason
    validation_result: str
    result: AgentResult | None = None
    faq_id: int | None = None
    similarity: float | None = None
    agent_called: bool = False
    timings: dict[str, float] = field(default_factory=dict)
    error: str | None = None

    def routing(self, request_id: str) -> RoutingInfo:
        return RoutingInfo(
            request_id=request_id,
            reason=self.reason,
            validation_result=self.validation_result,
            faq_id=self.faq_id,
            similarity=self.similarity,
            agent_called=self.agent_called,
            timings=dict(self.timings),
            error=self.error,
        )


def _text_result(
    text: str, *, state: AgentState, timings: dict[str, float]
) -> AgentResult:
    return AgentResult(
        status="success",
        message=text,
        content=[TextBlock(content=text)],
        state=state,
        metrics=AgentMetrics(),
        routing=None,
    )


class MessageRouter:
    """Маршрутизация сообщения: валидатор → intent-правила → FAQ → Agent."""

    def __init__(
        self,
        settings: Settings,
        *,
        faq: FAQService | None = None,
        validator: MessageValidator | None = None,
        intent_rules: IntentRules | None = None,
    ) -> None:
        self._settings = settings
        self._faq = faq or FAQService(settings)
        self._validator = validator or MessageValidator(
            max_chars=settings.message_max_chars,
            max_repeat_run=settings.message_max_repeat_run,
        )
        self._intent_rules = intent_rules or IntentRules()

    async def route(
        self,
        message: str,
        *,
        history: list[Any] | None = None,
        state: Any = None,
    ) -> RouterDecision:
        """Принять решение по сообщению. history/state используются только Agent'ом."""
        del history  # роутер не хранит и не изменяет историю
        timings: dict[str, float] = {}
        total_started = time.monotonic()

        validation_started = time.monotonic()
        validation = self._validator.validate(message)
        timings["validation_sec"] = round(time.monotonic() - validation_started, 4)
        if not validation.is_valid:
            prev_state = normalize_state(state)
            timings["total_sec"] = round(time.monotonic() - total_started, 4)
            return RouterDecision(
                reason="invalid",
                validation_result=validation.reason,
                result=_text_result(INVALID_REPLY, state=prev_state, timings=timings),
                timings=timings,
            )

        intent_started = time.monotonic()
        intent = self._intent_rules.classify(message)
        timings["intent_sec"] = round(time.monotonic() - intent_started, 4)

        if intent.kind == "direct_response":
            prev_state = normalize_state(state)
            timings["total_sec"] = round(time.monotonic() - total_started, 4)
            return RouterDecision(
                reason="direct_response",
                validation_result=validation.reason,
                result=_text_result(intent.reply or GREETING_REPLY, state=prev_state, timings=timings),
                timings=timings,
            )

        if intent.kind == "direct_agent":
            timings["total_sec"] = round(time.monotonic() - total_started, 4)
            log.info("Router: direct_agent (%s) — FAQ пропущен", intent.rule)
            return RouterDecision(
                reason="direct_agent",
                validation_result=validation.reason,
                agent_called=True,
                timings=timings,
            )

        # FAQ-поиск (embedding создаётся один раз внутри FAQService.search)
        if self._settings.faq_enabled:
            faq_started = time.monotonic()
            try:
                resolution = await asyncio.to_thread(self._faq.lookup, message)
            except Exception as exc:  # noqa: BLE001 — сбой FAQ не должен ломать обработку
                log.warning("FAQ недоступен, передаю запрос Agent: %s", exc, exc_info=True)
                timings["faq_sec"] = round(time.monotonic() - faq_started, 4)
                timings["total_sec"] = round(time.monotonic() - total_started, 4)
                return RouterDecision(
                    reason="agent_fallback",
                    validation_result=validation.reason,
                    agent_called=True,
                    timings=timings,
                    error=f"faq: {type(exc).__name__}",
                )
            timings["faq_sec"] = round(time.monotonic() - faq_started, 4)
            if resolution.matched and resolution.result is not None:
                timings.update(resolution.timings)
                timings["total_sec"] = round(time.monotonic() - total_started, 4)
                return RouterDecision(
                    reason="faq",
                    validation_result=validation.reason,
                    result=resolution.result,
                    faq_id=resolution.faq_id,
                    similarity=resolution.similarity,
                    timings=timings,
                )
            timings.update(resolution.timings)
            timings["total_sec"] = round(time.monotonic() - total_started, 4)
            return RouterDecision(
                reason="agent_fallback",
                validation_result=validation.reason,
                similarity=resolution.best_similarity,
                agent_called=True,
                timings=timings,
            )

        timings["faq_sec"] = 0.0
        timings["total_sec"] = round(time.monotonic() - total_started, 4)
        return RouterDecision(
            reason="agent_fallback",
            validation_result=validation.reason,
            agent_called=True,
            timings=timings,
        )


def log_routing(routing: RoutingInfo) -> None:
    """Единая структурированная запись маршрутизации запроса в лог."""
    log.info(
        "Route request_id=%s reason=%s validation=%s faq_id=%s similarity=%s "
        "agent_called=%s timings=%s%s",
        routing.request_id,
        routing.reason,
        routing.validation_result,
        routing.faq_id,
        "—" if routing.similarity is None else f"{routing.similarity:.4f}",
        routing.agent_called,
        routing.timings,
        f" error={routing.error}" if routing.error else "",
    )
