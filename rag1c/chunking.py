"""Смысловой чанкинг шага.

Шаг разбивается на смысловые единицы (цель, каждое действие, каждый пункт заполняемых
данных, результат) в естественном порядке. Единицы кодируются локальной моделью
эмбеддингов, после чего соседние единицы объединяются в один чанк, пока косинусная
близость между ними не ниже порога (CHUNK_MERGE_THRESHOLD). Смысловой разрыв —
низкая близость соседей — становится границей чанка. Механического деления по числу
токенов нет: длина чанка ограничена только предохранителем CHUNK_MAX_CHARS.

Длинные единицы (> UNIT_SPLIT_CHARS) делятся на предложения; предложения одного
абзаца считаются продолжением друг друга и разрываются только по предохранителю длины.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import numpy as np

from rag1c.config import Settings
from rag1c.embeddings import Embedder
from rag1c.extract import ExtractedStep

log = logging.getLogger(__name__)

KIND_TITLES = {
    "goal": "Цель действия",
    "action": "Описание действий",
    "data": "Заполняемые данные",
    "result": "Результат действия",
}

UNIT_SPLIT_CHARS = 350
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+(?=[А-ЯЁA-Z«(])")


@dataclass
class ChunkItem:
    kind: str
    text: str
    number: int | None = None
    is_continuation: bool = False


@dataclass
class ChunkDraft:
    order_number: int
    content: str
    kinds: list[str] = field(default_factory=list)
    items: list[ChunkItem] = field(default_factory=list)


def build_items(step: ExtractedStep) -> list[ChunkItem]:
    """Смысловые единицы шага в естественном порядке."""
    items: list[ChunkItem] = []
    if step.goal:
        items.append(ChunkItem("goal", step.goal))
    for i, action in enumerate(step.actions, 1):
        items.append(ChunkItem("action", action, number=i))
    for item in step.data:
        items.append(ChunkItem("data", item))
    if step.result:
        items.append(ChunkItem("result", step.result))
    return items


def _split_long_items(items: list[ChunkItem], limit: int = UNIT_SPLIT_CHARS) -> list[ChunkItem]:
    out: list[ChunkItem] = []
    for it in items:
        if len(it.text) <= limit:
            out.append(it)
            continue
        sentences = [s.strip() for s in SENTENCE_SPLIT_RE.split(it.text) if s.strip()]
        if len(sentences) <= 1:
            out.append(it)
            continue
        for j, sentence in enumerate(sentences):
            out.append(
                ChunkItem(
                    kind=it.kind,
                    text=sentence,
                    number=it.number if j == 0 else None,
                    is_continuation=j > 0,
                )
            )
    return out


def _kinds_of(items: list[ChunkItem]) -> list[str]:
    seen: list[str] = []
    for it in items:
        if not seen or seen[-1] != it.kind:
            seen.append(it.kind)
    return seen


def _render_body(items: list[ChunkItem]) -> str:
    """Собрать текст чанка из единиц, сохраняя разметку разделов шага."""
    lines: list[str] = []
    i = 0
    while i < len(items):
        kind = items[i].kind
        run: list[ChunkItem] = []
        while i < len(items) and items[i].kind == kind:
            run.append(items[i])
            i += 1
        texts = [t for t in (it.text for it in run) if t]
        if kind in ("goal", "result"):
            joined = " ".join(texts)
            lines.append(f"{KIND_TITLES[kind]}: {joined}")
            continue
        lines.append(f"{KIND_TITLES[kind]}:")
        for it in run:
            if it.is_continuation and lines:
                lines[-1] = f"{lines[-1]} {it.text}"
            elif kind == "action":
                prefix = f"{it.number}." if it.number is not None else "-"
                lines.append(f"{prefix} {it.text}")
            else:
                lines.append(f"- {it.text}")
    return "\n".join(lines)


def _render_chunk(process_title: str, step: ExtractedStep, items: list[ChunkItem]) -> str:
    context = f"Процесс: «{process_title}». Шаг {step.order_number}. «{step.title}»."
    return f"{context}\n{_render_body(items)}"


def _group_by_semantic_breaks(
    process_title: str,
    step: ExtractedStep,
    items: list[ChunkItem],
    embeddings: np.ndarray,
    threshold: float,
    max_chars: int,
) -> list[list[ChunkItem]]:
    """Разбить поток единиц на чанки по смысловым разрывам (низкая близость соседей)."""
    if not items:
        return []
    normed = embeddings.astype(np.float64)
    norms = np.linalg.norm(normed, axis=1, keepdims=True)
    normed = normed / np.maximum(norms, 1e-9)

    groups: list[list[ChunkItem]] = []
    cur: list[ChunkItem] = [items[0]]
    cur_sim = 1.0
    for idx in range(1, len(items)):
        it = items[idx]
        sim = float(np.dot(normed[idx - 1], normed[idx]))
        candidate = cur + [it]
        too_long = len(_render_chunk(process_title, step, candidate)) > max_chars
        linked = it.is_continuation or sim >= threshold
        if linked and not too_long:
            cur.append(it)
            cur_sim = min(cur_sim, sim)
            continue
        groups.append(cur)
        cur = [it]
        cur_sim = 1.0
    groups.append(cur)
    return groups


def chunk_step(
    process_title: str,
    step: ExtractedStep,
    embedder: Embedder,
    settings: Settings,
) -> list[ChunkDraft]:
    """Разбить шаг на смысловые чанки (с префиксом контекста «процесс + шаг»)."""
    items = _split_long_items(build_items(step))
    if not items:
        return [
            ChunkDraft(
                order_number=1,
                content=(
                    f"Процесс: «{process_title}». Шаг {step.order_number}. «{step.title}».\n"
                    f"{step.content}"
                ),
                kinds=["step"],
                items=[],
            )
        ]

    vectors = embedder.embed_documents([it.text for it in items])
    groups = _group_by_semantic_breaks(
        process_title, step, items, vectors,
        threshold=settings.chunk_merge_threshold,
        max_chars=settings.chunk_max_chars,
    )
    drafts: list[ChunkDraft] = []
    for group in groups:
        drafts.append(
            ChunkDraft(
                order_number=len(drafts) + 1,
                content=_render_chunk(process_title, step, group),
                kinds=_kinds_of(group),
                items=group,
            )
        )
    return drafts


def preview_chunks(
    process_title: str,
    step: ExtractedStep,
    embedder: Embedder,
    settings: Settings,
    thresholds: list[float],
) -> dict[float, list[ChunkDraft]]:
    """Диагностика: варианты разбиения шага при разных порогах (без записи в БД)."""
    items = _split_long_items(build_items(step))
    vectors = embedder.embed_documents([it.text for it in items])
    out: dict[float, list[ChunkDraft]] = {}
    for thr in thresholds:
        groups = _group_by_semantic_breaks(
            process_title, step, items, vectors, threshold=thr,
            max_chars=settings.chunk_max_chars,
        )
        out[thr] = [
            ChunkDraft(
                order_number=i + 1,
                content=_render_chunk(process_title, step, g),
                kinds=_kinds_of(g),
                items=g,
            )
            for i, g in enumerate(groups)
        ]
    return out
