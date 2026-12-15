"""Извлечение структуры процесса из DOCX: процесс → шаги → изображения.

Документ собран по единому шаблону:
  Title            — название процесса
  Normal           — «Цель документа: …»
  Heading 2        — «Шаг N. <название>»
    1. Название шага: …
    2. Цель действия: …
    3. Описание действий:  + нумерованные абзацы действий
    4. Заполняемые данные: + абзацы List Bullet (или пояснение «данные не заполняются»)
    5. Результат действия: …
    6. Связанные изображения: + картинки с подписями «Рис. N. …» и «Красной рамкой выделено: …»
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn

log = logging.getLogger(__name__)

STEP_HEADING_RE = re.compile(r"^Шаг\s+(\d+)\s*[.\-–—:)]?\s*(.*)$")
CAPTION_RE = re.compile(r"^Рис\.?\s*(\d+)?\s*[.:]?\s*(.*)$")
HIGHLIGHT_RE = re.compile(r"^Красной рамкой выделено:\s*(.*)$")
ACTION_NUM_RE = re.compile(r"^(\d+)\s*[.)]\s*(.*)$")
BULLET_RE = re.compile(r"^[•\-\u2022\u00b7*]\s*")

MARKERS = [
    ("name", re.compile(r"^1\.\s*Название шага:\s*(.*)$")),
    ("goal", re.compile(r"^2\.\s*Цель действия:\s*(.*)$")),
    ("actions", re.compile(r"^3\.\s*Описание действий:\s*$")),
    ("data", re.compile(r"^4\.\s*Заполняемые данные:\s*$")),
    ("result", re.compile(r"^5\.\s*Результат действия:\s*(.*)$")),
    ("images", re.compile(r"^6\.\s*Связанные изображения:\s*$")),
]

CONTENT_TYPES_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/gif": "gif",
    "image/bmp": "bmp",
    "image/tiff": "tiff",
    "image/x-emf": "emf",
    "image/x-wmf": "wmf",
    "image/svg+xml": "svg",
}


class ExtractionError(Exception):
    """Документ не удалось корректно разобрать; сообщение содержит проблемный фрагмент."""


@dataclass
class ExtractedImage:
    order_number: int
    caption: str | None
    highlights: str | None
    blob: bytes
    ext: str
    source_rel_id: str = ""

    @property
    def description(self) -> str | None:
        parts = [p for p in (self.caption, self.highlights) if p]
        return "; ".join(parts) if parts else None


@dataclass
class ExtractedStep:
    order_number: int
    title: str
    goal: str = ""
    actions: list[str] = field(default_factory=list)
    data: list[str] = field(default_factory=list)
    result: str = ""
    images: list[ExtractedImage] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def short_description(self) -> str:
        if self.goal:
            return self.goal
        if self.actions:
            return self.actions[0]
        return self.title

    @property
    def content(self) -> str:
        lines: list[str] = []
        if self.goal:
            lines.append(f"Цель действия: {self.goal}")
        if self.actions:
            lines.append("Описание действий:")
            for i, a in enumerate(self.actions, 1):
                lines.append(f"{i}. {a}")
        if self.data:
            lines.append("Заполняемые данные:")
            lines.extend(f"- {item}" for item in self.data)
        if self.result:
            lines.append(f"Результат действия: {self.result}")
        return "\n".join(lines)


@dataclass
class ExtractedProcess:
    title: str
    description: str
    source_file_path: str
    source_file_name: str
    content_hash: str
    steps: list[ExtractedStep]

    @property
    def slug(self) -> str:
        return slugify(Path(self.source_file_name).stem)


def slugify(text: str, max_length: int = 80) -> str:
    translit = {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
        "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
    out = []
    for ch in text.lower():
        if ch in translit:
            out.append(translit[ch])
        elif ch.isalnum():
            out.append(ch)
        else:
            out.append("_")
    slug = re.sub(r"_+", "_", "".join(out)).strip("_")
    return (slug or "doc")[:max_length]


def _paragraph_image_blips(paragraph) -> list[tuple[str, bytes, str]]:
    """Вернуть картинки, встроенные в абзац, в порядке следования."""
    result: list[tuple[str, bytes, str]] = []
    for drawing in paragraph._p.findall(".//" + qn("w:drawing")):
        for blip in drawing.findall(".//" + qn("a:blip")):
            rid = blip.get(qn("r:embed"))
            if not rid:
                continue
            part = paragraph.part.related_parts.get(rid)
            if part is None:
                continue
            content_type = getattr(part, "content_type", "") or ""
            ext = CONTENT_TYPES_EXT.get(content_type.lower())
            if not ext:
                ext = Path(getattr(part, "partname", "image.png")).suffix.lstrip(".") or "png"
            result.append((rid, part.blob, ext))
    return result


def extract_process(docx_path: Path, docs_root: Path | None = None) -> ExtractedProcess:
    """Разобрать docx-инструкцию в структуру «процесс → шаги → изображения»."""
    docx_path = Path(docx_path)
    raw = docx_path.read_bytes()
    content_hash = hashlib.sha256(raw).hexdigest()[:16]
    try:
        doc = Document(str(docx_path))
    except Exception as exc:  # noqa: BLE001
        raise ExtractionError(f"{docx_path.name}: не удалось открыть документ: {exc}") from exc

    title = ""
    description_parts: list[str] = []
    steps: list[ExtractedStep] = []

    cur: ExtractedStep | None = None
    cur_field: str | None = None
    last_image: ExtractedImage | None = None
    paragraph_index = 0

    def fail(message: str, text: str) -> None:
        raise ExtractionError(
            f"{docx_path.name}: {message}; абзац #{paragraph_index}: «{text[:160]}»"
        )

    def new_step(number: int, step_title: str) -> ExtractedStep:
        step = ExtractedStep(order_number=number, title=step_title.strip())
        steps.append(step)
        return step

    for paragraph in doc.paragraphs:
        paragraph_index += 1
        text = (paragraph.text or "").strip()
        style = (paragraph.style.name or "") if paragraph.style is not None else ""
        blips = _paragraph_image_blips(paragraph)

        # Картинки в шаге — часть блока «6. Связанные изображения».
        if blips and cur is not None:
            for rid, blob, ext in blips:
                img = ExtractedImage(
                    order_number=len(cur.images) + 1,
                    caption=None,
                    highlights=None,
                    blob=blob,
                    ext=ext,
                    source_rel_id=rid,
                )
                cur.images.append(img)
                last_image = img
            continue

        if style == "Title" and not text:
            continue

        if style == "Title" and cur is None and not title:
            title = text
            continue

        heading = STEP_HEADING_RE.match(text) if style.startswith("Heading") else None
        if heading:
            number = int(heading.group(1))
            step_title = heading.group(2).strip()
            cur = new_step(number, step_title)
            cur_field = None
            last_image = None
            continue

        if cur is None:
            if not text:
                continue
            if text.lower().startswith("цель документа:"):
                description_parts.append(text.split(":", 1)[1].strip())
            elif not title:
                title = text
            else:
                description_parts.append(text)
            continue

        # Внутри шага: проверяем маркеры полей.
        matched_marker = None
        for key, pattern in MARKERS:
            m = pattern.match(text)
            if m:
                matched_marker = (key, m)
                break

        if matched_marker:
            key, m = matched_marker
            cur_field = key
            tail = (m.group(1) or "").strip() if m.re.groups >= 1 else ""
            if key == "name":
                if tail:
                    cur.title = tail
            elif key == "goal":
                if tail:
                    cur.goal = tail
            elif key == "result":
                if tail:
                    cur.result = tail
            elif key == "images":
                last_image = None
            continue

        if not text:
            continue

        if cur_field == "goal":
            cur.goal = f"{cur.goal} {text}".strip()
        elif cur_field == "result":
            cur.result = f"{cur.result} {text}".strip()
        elif cur_field == "actions":
            m = ACTION_NUM_RE.match(text)
            action_text = BULLET_RE.sub("", (m.group(2) if m else text)).strip()
            if action_text:
                cur.actions.append(action_text)
        elif cur_field == "data":
            item = BULLET_RE.sub("", text).strip()
            if item:
                cur.data.append(item)
        elif cur_field == "images":
            hm = HIGHLIGHT_RE.match(text)
            cm = CAPTION_RE.match(text)
            if hm:
                if last_image is not None:
                    last_image.highlights = hm.group(1).strip()
                else:
                    cur.warnings.append(f"пояснение без изображения: {text[:80]}")
            elif cm and text.lower().startswith("рис"):
                if last_image is not None:
                    last_image.caption = text
                else:
                    cur.warnings.append(f"подпись без изображения: {text[:80]}")
            else:
                # произвольное пояснение к изображениям (например, «для шага скриншоты не предусмотрены»)
                if last_image is None:
                    cur.warnings.append(f"текст в блоке изображений без картинки: {text[:80]}")
        else:
            fail("текст вне известных разделов шага", text)

    source_rel = str(docx_path)
    if docs_root is not None:
        try:
            source_rel = str(docx_path.resolve().relative_to(Path(docs_root).resolve()))
        except ValueError:
            source_rel = str(docx_path)

    if not title:
        title = docx_path.stem
    if not steps:
        raise ExtractionError(
            f"{docx_path.name}: не найдено ни одного шага (заголовки «Шаг N. …»)"
        )

    for step in steps:
        if not step.title:
            raise ExtractionError(f"{docx_path.name}: шаг {step.order_number} без названия")
        if not step.actions and not step.data and not step.goal and not step.result:
            raise ExtractionError(
                f"{docx_path.name}: шаг {step.order_number} «{step.title}» пустой"
            )

    steps.sort(key=lambda s: s.order_number)
    return ExtractedProcess(
        title=title,
        description=" ".join(p for p in description_parts if p).strip(),
        source_file_path=source_rel.replace("\\", "/"),
        source_file_name=docx_path.name,
        content_hash=content_hash,
        steps=steps,
    )
