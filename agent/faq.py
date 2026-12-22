"""FAQ-слой: готовые ответы о процессах и шагах до вызова основного RAG-агента.

FAQ хранится в отдельной таблице `faq_entries` (вопрос + embedding вопроса + ответ).
Файлы и изображения не дублируются: они берутся по связям process_id/step_id из
существующих таблиц базы знаний.
"""

from __future__ import annotations

import logging
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel, Field, model_validator

from agent.schemas import (
    AgentMetrics,
    AgentResult,
    AgentState,
    Attachment,
    CurrentTopic,
    FaqButton,
    FaqPage,
    ImageAsset,
    ImageBlock,
    TextBlock,
)
from rag1c.config import PROJECT_ROOT, Settings
from rag1c.embeddings import get_embedder
from rag1c.store import KnowledgeStore

log = logging.getLogger(__name__)

FAQLevel = Literal["process", "step"]
FAQ_PAGE_SIZE = 10
FAQ_BUTTON_LABEL_MAX = 60
FAQ_UNAVAILABLE_MESSAGE = "Этот быстрый ответ больше недоступен. Задайте вопрос текстом."
_STEP_TITLE_PREFIX_RE = re.compile(r"^\s*шаг\s*\d+\s*[\.\:\-]?\s*", re.IGNORECASE)


def _find_step(store: KnowledgeStore, process_id: int, step_id: int) -> dict[str, Any] | None:
    tree = store.get_process_tree(process_id)
    for step in tree.get("steps") or []:
        if int(step.get("id") or 0) == int(step_id):
            return step
    return None


def _selected_step_note(step: dict[str, Any] | None) -> str | None:
    if not step:
        return None
    title = str(step.get("title") or "").strip()
    if not title:
        return None
    if title.lower().startswith("шаг"):
        return f"Вы выбрали {title[0].lower() + title[1:]}"
    order = step.get("order_number")
    if order is not None:
        return f"Вы выбрали шаг {order}. {title}"
    return f"Вы выбрали: {title}"


class FAQEntry(BaseModel):
    """Запись FAQ. Для PROCESS задаётся process_id, для STEP — process_id и step_id."""

    id: int
    question: str
    answer: str
    level: FAQLevel
    process_id: int
    step_id: int | None = None
    embedding: list[float] = Field(default_factory=list)
    is_active: bool = True

    @model_validator(mode="after")
    def _check_level(self) -> "FAQEntry":
        if self.level == "process" and self.step_id is not None:
            raise ValueError("Для FAQ уровня process step_id должен быть пустым")
        if self.level == "step" and self.step_id is None:
            raise ValueError("Для FAQ уровня step обязателен step_id")
        return self


@dataclass
class FAQSearchOutcome:
    """Результат семантического поиска по FAQ (без сборки ответа)."""

    entry: FAQEntry | None = None
    similarity: float | None = None  # similarity уверенного совпадения
    best_similarity: float | None = None  # лучший score среди всех кандидатов
    best_faq_id: int | None = None
    ambiguous: bool = False
    timings: dict[str, float] = field(default_factory=dict)


@dataclass
class FAQResolution:
    """Итог работы FAQService: найденный ответ или причина перехода в Agent."""

    matched: bool = False
    result: AgentResult | None = None
    faq_id: int | None = None
    similarity: float | None = None
    best_similarity: float | None = None
    ambiguous: bool = False
    timings: dict[str, float] = field(default_factory=dict)


def _resolve_doc_path(settings: Settings, path_value: str) -> Path:
    path = Path(path_value)
    if path.is_absolute():
        return path
    return settings.docs_dir / path


def _resolve_image_path(path_value: str) -> Path:
    path = Path(path_value)
    if path.is_absolute():
        return path
    return PROJECT_ROOT / path


def _normalize_question(question: str) -> str:
    text = (question or "").strip()
    if not text:
        raise ValueError("Вопрос FAQ не может быть пустым")
    return text


def _normalize_answer(answer: str) -> str:
    text = (answer or "").strip()
    if not text:
        raise ValueError("Ответ FAQ не может быть пустым")
    return text


def _step_label(step: dict[str, Any]) -> str:
    title = str(step.get("title") or "").strip()
    order_number = step.get("order_number")
    if title.lower().startswith("шаг"):
        return title
    if order_number is not None:
        return f"Шаг {order_number}. {title}" if title else f"Шаг {order_number}"
    return title


def _lower_first(text: str) -> str:
    text = (text or "").strip()
    return (text[:1].lower() + text[1:]) if text else text


def _button_text(text: str) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= FAQ_BUTTON_LABEL_MAX:
        return value
    return value[: FAQ_BUTTON_LABEL_MAX - 1].rstrip() + "…"


def _step_title_without_prefix(title: str) -> str:
    raw = (title or "").strip()
    clean = _STEP_TITLE_PREFIX_RE.sub("", raw).strip()
    return clean or raw


def _sorted_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        steps,
        key=lambda step: (
            step.get("order_number") is None,
            step.get("order_number") or 0,
            step.get("id") or 0,
        ),
    )


def build_process_question(title: str) -> str:
    """Сгенерировать естественный тестовый вопрос для процесса."""
    base = (title or "").strip()
    if not base:
        return "Как выполнить процесс?"
    base = base.split(":", 1)[0].strip() or base
    lower = base.lower()
    for prefix in ("Оформление ", "Формирование "):
        if lower.startswith(prefix.lower()):
            rest = base[len(prefix):].strip()
            if rest:
                return f"Как выполнить {prefix.strip().lower()} {_lower_first(rest)}?"
    return f"Как выполнить: {_lower_first(base)}?"


def build_step_question(
    title: str,
    *,
    process_title: str | None = None,
    duplicate: bool = False,
) -> str:
    """Сгенерировать вопрос по шагу: «Как <действие шага>?»."""
    clean = _step_title_without_prefix(title).rstrip(" ?!.")
    if not clean:
        return "Как выполнить шаг?"
    question = f"Как {_lower_first(clean)}?"
    if duplicate and process_title:
        short_title = process_title.split(":", 1)[0].strip()
        if short_title:
            question = f"{question[:-1]} в процессе «{short_title}»?"
    return question


def build_process_faq_answer(store: KnowledgeStore, process_id: int) -> str:
    """Собрать структурированный ответ PROCESS по данным процесса и его шагов."""
    tree = store.get_process_tree(process_id)
    title = str(tree.get("title") or "").strip()
    description = (tree.get("description") or "").strip()
    lines = [title]
    if description:
        lines += ["", description]
    steps = tree.get("steps") or []
    if steps:
        lines += ["", "Основные этапы:"]
        for step in steps:
            label = _step_label(step)
            if label:
                lines.append(label)
    source_file_name = str(tree.get("source_file_name") or "").strip()
    if source_file_name:
        lines += ["", f"Связанный файл: {source_file_name}"]
    return "\n".join(lines).strip()


def build_step_faq_answer(store: KnowledgeStore, process_id: int, step_id: int) -> str:
    """Собрать полный структурированный ответ STEP из содержимого шага."""
    tree = store.get_process_tree(process_id)
    step = next((item for item in tree.get("steps") or [] if item.get("id") == step_id), None)
    if step is None:
        raise ValueError(f"Шаг {step_id} не принадлежит процессу {process_id}")
    label = _step_label(step)
    content = (step.get("content") or "").strip()
    if not content:
        content = (step.get("short_description") or "").strip()
    return f"{label}\n\n{content}".strip() if content else label


class FAQService:
    """Поиск по FAQ, сборка ответа с вложениями и CRUD для FAQ-записей."""

    def __init__(
        self,
        settings: Settings,
        *,
        store: KnowledgeStore | None = None,
        embedder: Any = None,
    ) -> None:
        self._settings = settings
        self._store = store
        self._embedder = embedder

    # ---------- embeddings / store ----------

    def _get_embedder(self):
        return self._embedder or get_embedder(self._settings)

    def _embed_question(self, text: str) -> np.ndarray:
        return np.asarray(self._get_embedder().embed_query(text), dtype=np.float32)

    def _fetch_process(self, store: KnowledgeStore, process_id: int) -> dict[str, Any] | None:
        rows = store.get_processes_by_ids([process_id])
        return rows[0] if rows else None

    def _step_button_rows(
        self, store: KnowledgeStore, process_id: int
    ) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Пары (шаг из дерева, активная FAQ-запись шага) в порядке шагов процесса."""
        tree = store.get_process_tree(process_id)
        steps = _sorted_steps(tree.get("steps") or [])
        rows = store.list_faq(active_only=True)
        by_step: dict[int, dict[str, Any]] = {}
        for row in rows:
            if row.get("level") != "step" or row.get("step_id") is None:
                continue
            if int(row.get("process_id") or 0) == int(process_id):
                by_step[int(row["step_id"])] = row
        items: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for step in steps:
            step_id = step.get("id")
            if step_id is None:
                continue
            entry = by_step.get(int(step_id))
            if entry is not None:
                items.append((step, entry))
        return items

    def _process_page_buttons(
        self,
        store: KnowledgeStore,
        process_id: int,
        page: int = 0,
        exclude_step_id: int | None = None,
    ) -> FaqPage:
        items = self._step_button_rows(store, process_id)
        if exclude_step_id is not None:
            items = [
                (step, entry)
                for step, entry in items
                if int(step.get("id") or 0) != int(exclude_step_id)
            ]
        total = len(items)
        pages = max(1, (total + FAQ_PAGE_SIZE - 1) // FAQ_PAGE_SIZE)
        page = max(0, min(int(page), pages - 1))
        start = page * FAQ_PAGE_SIZE
        buttons = [
            FaqButton(label=_button_text(_step_label(step)), faq_id=int(entry["id"]))
            for step, entry in items[start:start + FAQ_PAGE_SIZE]
        ]
        if page > 0:
            buttons.append(
                FaqButton(
                    label="◀",
                    process_id=int(process_id),
                    page=page - 1,
                    exclude_step_id=exclude_step_id,
                )
            )
        if page + 1 < pages:
            buttons.append(
                FaqButton(
                    label="▶",
                    process_id=int(process_id),
                    page=page + 1,
                    exclude_step_id=exclude_step_id,
                )
            )
        return FaqPage(
            process_id=int(process_id),
            page=page,
            pages=pages,
            buttons=buttons,
            exclude_step_id=exclude_step_id,
        )

    def page(
        self, process_id: int, page: int = 0, exclude_step_id: int | None = None
    ) -> FaqPage:
        """Получить страницу кнопок шагов процесса (для перелистывания)."""
        if self._store is not None:
            return self._process_page_buttons(
                self._store, process_id, page, exclude_step_id
            )
        with KnowledgeStore(self._settings) as store:
            return self._process_page_buttons(store, process_id, page, exclude_step_id)

    def open(self, faq_id: int) -> AgentResult:
        """Открыть готовый ответ FAQ по id (нажатие inline-кнопки)."""
        if not self._settings.faq_enabled:
            return self._unavailable_result()
        if self._store is not None:
            return self._open_with_store(self._store, faq_id)
        with KnowledgeStore(self._settings) as store:
            return self._open_with_store(store, faq_id)

    def _open_with_store(self, store: KnowledgeStore, faq_id: int) -> AgentResult:
        row = store.get_faq(faq_id)
        if not row or not row.get("is_active"):
            return self._unavailable_result()
        entry = FAQEntry.model_validate(row)
        return self._build_result(store, entry)

    @staticmethod
    def _unavailable_result() -> AgentResult:
        return AgentResult(
            status="not_found",
            message=FAQ_UNAVAILABLE_MESSAGE,
            metrics=AgentMetrics(),
        )

    # ---------- поиск и сборка ответа ----------

    def search(self, message: str) -> FAQSearchOutcome:
        """Найти уверенное и однозначное совпадение FAQ для сообщения."""
        timings: dict[str, float] = {}
        started = time.monotonic()
        vector = self._embed_question(message)
        timings["embedding_sec"] = round(time.monotonic() - started, 4)

        search_started = time.monotonic()
        if self._store is not None:
            hits = self._store.search_faq(
                vector, limit=max(1, self._settings.faq_search_limit)
            )
        else:
            with KnowledgeStore(self._settings) as store:
                hits = store.search_faq(
                    vector, limit=max(1, self._settings.faq_search_limit)
                )
        timings["search_sec"] = round(time.monotonic() - search_started, 4)

        best_similarity = float(hits[0]["similarity"]) if hits else None
        best_faq_id = int(hits[0]["id"]) if hits else None

        threshold = float(self._settings.faq_min_similarity)
        margin = float(self._settings.faq_ambiguity_margin)
        confident = [hit for hit in hits if float(hit["similarity"]) >= threshold]
        if not confident:
            return FAQSearchOutcome(
                best_similarity=best_similarity,
                best_faq_id=best_faq_id,
                timings=timings,
            )

        top = confident[0]
        top_score = float(top["similarity"])
        ambiguous = False
        if len(confident) >= 2:
            second_score = float(confident[1]["similarity"])
            if top_score - second_score < margin:
                ambiguous = True
        if ambiguous:
            log.info(
                "FAQ: неоднозначное совпадение (top id=%s score=%.4f, второй score=%.4f)",
                top.get("id"), top_score, float(confident[1]["similarity"]),
            )
            return FAQSearchOutcome(
                similarity=top_score,
                best_similarity=best_similarity,
                best_faq_id=best_faq_id,
                ambiguous=True,
                timings=timings,
            )

        entry = FAQEntry.model_validate(
            {
                "id": top["id"],
                "question": top["question"],
                "answer": top["answer"],
                "level": top["level"],
                "process_id": top["process_id"],
                "step_id": top.get("step_id"),
                "embedding": [],
                "is_active": bool(top.get("is_active", True)),
            }
        )
        return FAQSearchOutcome(
            entry=entry,
            similarity=top_score,
            best_similarity=best_similarity,
            best_faq_id=best_faq_id,
            timings=timings,
        )

    def lookup(self, message: str, *, previous_state: AgentState | None = None) -> FAQResolution:
        """Найти FAQ и сразу собрать готовый AgentResult с вложениями."""
        outcome = self.search(message)
        if outcome.entry is None:
            return FAQResolution(
                matched=False,
                similarity=outcome.similarity,
                best_similarity=outcome.best_similarity,
                ambiguous=outcome.ambiguous,
                timings=outcome.timings,
            )
        started = time.monotonic()
        if self._store is not None:
            result = self._build_result(self._store, outcome.entry)
        else:
            with KnowledgeStore(self._settings) as store:
                result = self._build_result(store, outcome.entry)
        timings = {**outcome.timings, "answer_sec": round(time.monotonic() - started, 4)}
        return FAQResolution(
            matched=True,
            result=result,
            faq_id=outcome.entry.id,
            similarity=outcome.similarity,
            best_similarity=outcome.best_similarity,
            timings=timings,
        )

    def _build_result(self, store: KnowledgeStore, entry: FAQEntry) -> AgentResult:
        process = self._fetch_process(store, entry.process_id) or {}
        process_title = str(process.get("title") or entry.question).strip() or entry.question
        attachments: list[Attachment] = []
        images: list[ImageAsset] = []
        buttons: list[FaqButton] = []
        blocks: list[Any] = [TextBlock(content=entry.answer)]

        note: str | None = None
        if entry.level == "process":
            try:
                buttons = self._process_page_buttons(store, entry.process_id, 0).buttons
            except Exception:  # noqa: BLE001 — кнопки не должны ломать готовый ответ
                log.exception("FAQ: не удалось собрать кнопки шагов процесса %s", entry.process_id)
            source_path = str(process.get("source_file_path") or "").strip()
            source_name = str(process.get("source_file_name") or "").strip()
            if source_path:
                abs_path = _resolve_doc_path(self._settings, source_path)
                if abs_path.is_file():
                    attachments.append(
                        Attachment(
                            type="file",
                            path=str(abs_path),
                            description=source_name or abs_path.name,
                        )
                    )
        elif entry.step_id is not None:
            try:
                buttons = self._process_page_buttons(
                    store, entry.process_id, 0, exclude_step_id=entry.step_id
                ).buttons
            except Exception:  # noqa: BLE001 — кнопки не должны ломать готовый ответ
                log.exception("FAQ: не удалось собрать кнопки шагов процесса %s", entry.process_id)
            note_step = _find_step(store, entry.process_id, entry.step_id)
            note = _selected_step_note(note_step)
            for row in store.get_images_by_step_ids([entry.step_id]):
                abs_path = _resolve_image_path(str(row.get("image_path") or ""))
                if not abs_path.is_file():
                    continue
                image_id = int(row["id"])
                description = (
                    str(row.get("caption") or "").strip()
                    or str(row.get("description") or "").strip()
                    or f"Шаг {entry.step_id}"
                )
                images.append(
                    ImageAsset(image_id=image_id, path=str(abs_path), description=description)
                )
                blocks.append(ImageBlock(image_id=image_id))

        state = AgentState(
            current_topic=CurrentTopic(title=process_title, process_id=entry.process_id)
        )
        return AgentResult(
            status="success",
            message=entry.answer,
            content=blocks,
            faq_buttons=buttons,
            faq_note=note,
            images=images,
            attachments=attachments,
            state=state,
            metrics=AgentMetrics(),
        )

    # ---------- CRUD ----------

    def _validate_target(
        self, store: KnowledgeStore, process_id: int, step_id: int | None
    ) -> None:
        tree = store.get_process_tree(process_id)
        if step_id is None:
            return
        if not any(step.get("id") == step_id for step in tree.get("steps") or []):
            raise ValueError(f"Шаг {step_id} не принадлежит процессу {process_id}")

    def create(
        self,
        question: str,
        answer: str,
        *,
        process_id: int,
        step_id: int | None = None,
        level: FAQLevel | None = None,
    ) -> FAQEntry:
        question = _normalize_question(question)
        answer = _normalize_answer(answer)
        resolved_level: FAQLevel = level or ("step" if step_id is not None else "process")
        if resolved_level == "process":
            step_id = None
        elif step_id is None:
            raise ValueError("Для FAQ уровня step нужен step_id")
        vector = self._embed_question(question)
        if self._store is not None:
            self._validate_target(self._store, process_id, step_id)
            row = self._store.create_faq(
                question, answer, resolved_level, process_id, step_id, vector
            )
        else:
            with KnowledgeStore(self._settings) as store:
                self._validate_target(store, process_id, step_id)
                row = store.create_faq(
                    question, answer, resolved_level, process_id, step_id, vector
                )
        return FAQEntry.model_validate(row)

    def get(self, faq_id: int) -> FAQEntry | None:
        if self._store is not None:
            row = self._store.get_faq(faq_id)
        else:
            with KnowledgeStore(self._settings) as store:
                row = store.get_faq(faq_id)
        return FAQEntry.model_validate(row) if row else None

    def list(self, *, active_only: bool = False) -> list[FAQEntry]:
        if self._store is not None:
            rows = self._store.list_faq(active_only=active_only)
        else:
            with KnowledgeStore(self._settings) as store:
                rows = store.list_faq(active_only=active_only)
        return [FAQEntry.model_validate(row) for row in rows]

    def update(
        self,
        faq_id: int,
        *,
        question: str | None = None,
        answer: str | None = None,
        process_id: int | None = None,
        step_id: int | None = None,
        step_id_provided: bool = False,
        level: FAQLevel | None = None,
        is_active: bool | None = None,
    ) -> FAQEntry | None:
        """Обновить FAQ. Embedding пересчитывается только при изменении вопроса."""
        if self._store is not None:
            existing = self._store.get_faq(faq_id)
        else:
            with KnowledgeStore(self._settings) as store:
                existing = store.get_faq(faq_id)
        if existing is None:
            return None

        fields: dict[str, Any] = {}
        if question is not None:
            new_question = _normalize_question(question)
            if new_question != existing.get("question"):
                fields["question"] = new_question
                fields["embedding"] = self._embed_question(new_question)
        if answer is not None:
            new_answer = _normalize_answer(answer)
            if new_answer != existing.get("answer"):
                fields["answer"] = new_answer
        target_process_id = process_id if process_id is not None else int(existing["process_id"])
        target_step_id = step_id if step_id_provided else existing.get("step_id")
        if level is not None:
            resolved_level = level
        elif process_id is not None or step_id_provided:
            resolved_level = "step" if target_step_id is not None else "process"
        else:
            resolved_level = str(existing["level"])  # type: ignore[assignment]
        if resolved_level == "process":
            target_step_id = None
        elif target_step_id is None:
            raise ValueError("Для FAQ уровня step нужен step_id")
        if process_id is not None or step_id_provided or level is not None:
            fields["process_id"] = target_process_id
            fields["step_id"] = target_step_id
            fields["level"] = resolved_level
        if is_active is not None and bool(is_active) != bool(existing.get("is_active")):
            fields["is_active"] = bool(is_active)
        if not fields:
            return FAQEntry.model_validate(existing)

        if self._store is not None:
            self._validate_target(self._store, target_process_id, target_step_id)
            row = self._store.update_faq(faq_id, fields)
        else:
            with KnowledgeStore(self._settings) as store:
                self._validate_target(store, target_process_id, target_step_id)
                row = store.update_faq(faq_id, fields)
        return FAQEntry.model_validate(row) if row else None

    def set_active(self, faq_id: int, active: bool) -> FAQEntry | None:
        if self._store is not None:
            row = self._store.set_faq_active(faq_id, active)
        else:
            with KnowledgeStore(self._settings) as store:
                row = store.set_faq_active(faq_id, active)
        return FAQEntry.model_validate(row) if row else None

    def seed_processes(
        self, process_ids: list[int], *, update_existing: bool = True
    ) -> dict[str, int]:
        """Создать/обновить FAQ процесса и всех его шагов (идемпотентно)."""
        ids: list[int] = []
        for process_id in process_ids:
            value = int(process_id)
            if value not in ids:
                ids.append(value)
        if not ids:
            raise ValueError("Укажите хотя бы один process_id для FAQ")
        if self._store is not None:
            return self._seed_processes_with_store(self._store, ids, update_existing)
        with KnowledgeStore(self._settings) as store:
            return self._seed_processes_with_store(store, ids, update_existing)

    def _seed_processes_with_store(
        self, store: KnowledgeStore, process_ids: list[int], update_existing: bool
    ) -> dict[str, int]:
        stats = {"created": 0, "updated": 0, "skipped": 0}
        trees: dict[int, dict[str, Any]] = {}
        for pid in process_ids:
            try:
                tree = store.get_process_tree(pid)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"Процесс {pid} не найден") from exc
            if not tree:
                raise ValueError(f"Процесс {pid} не найден")
            trees[pid] = tree

        title_counts: Counter[str] = Counter()
        for tree in trees.values():
            for step in tree.get("steps") or []:
                key = _step_title_without_prefix(str(step.get("title") or "")).lower()
                title_counts[key] += 1

        existing_rows = store.list_faq(active_only=False)
        by_key: dict[tuple[str, int, int | None], dict[str, Any]] = {}
        for row in existing_rows:
            raw_step_id = row.get("step_id")
            key = (
                str(row.get("level")),
                int(row.get("process_id") or 0),
                int(raw_step_id) if raw_step_id is not None else None,
            )
            by_key[key] = row

        def upsert(
            question: str, answer: str, level: FAQLevel, process_id: int, step_id: int | None
        ) -> None:
            key = (level, int(process_id), step_id)
            existing = by_key.get(key)
            if existing is not None:
                fields: dict[str, Any] = {}
                if existing.get("question") != question:
                    fields["question"] = question
                    fields["embedding"] = self._embed_question(question)
                if existing.get("answer") != answer:
                    fields["answer"] = answer
                if fields and update_existing:
                    updated = store.update_faq(int(existing["id"]), fields)
                    if updated:
                        by_key[key] = updated
                    stats["updated"] += 1
                else:
                    stats["skipped"] += 1
                return
            vector = self._embed_question(question)
            row = store.create_faq(question, answer, level, process_id, step_id, vector)
            by_key[key] = row
            stats["created"] += 1

        for pid, tree in trees.items():
            process_title = str(tree.get("title") or "").strip()
            upsert(
                build_process_question(process_title),
                build_process_faq_answer(store, pid),
                "process",
                pid,
                None,
            )
            for step in _sorted_steps(tree.get("steps") or []):
                raw_step_id = step.get("id")
                if raw_step_id is None:
                    continue
                step_id = int(raw_step_id)
                title = str(step.get("title") or "").strip()
                duplicate = title_counts[_step_title_without_prefix(title).lower()] > 1
                upsert(
                    build_step_question(
                        title, process_title=process_title, duplicate=duplicate
                    ),
                    build_step_faq_answer(store, pid, step_id),
                    "step",
                    pid,
                    step_id,
                )
        return stats
