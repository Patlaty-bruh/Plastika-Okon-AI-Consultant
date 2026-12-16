"""Проверка вложений, которые вернул агент.

Агенту не доверяем пути: отправляем только существующие файлы разрешённых типов
внутри каталогов базы знаний (документы и извлечённые изображения).
"""

from __future__ import annotations

import logging
from pathlib import Path

from agent.schemas import Attachment

log = logging.getLogger(__name__)

IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
DOCUMENT_SUFFIXES = frozenset({".docx", ".pdf"})


def resolve_attachment(attachment: Attachment, roots: list[Path]) -> Path | None:
    """Вернуть безопасный абсолютный путь к файлу или None (вложение отклонено)."""
    raw = attachment.path
    candidate = Path(raw)
    if not candidate.is_absolute():
        log.warning("Вложение отклонено (относительный путь): %s", raw)
        return None
    try:
        # resolve(strict=True) раскрывает symlink'и и отсекает несуществующие файлы
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        log.warning("Вложение отклонено (файл не найден): %s", raw)
        return None
    if not resolved.is_file():
        log.warning("Вложение отклонено (не файл): %s", raw)
        return None
    if not any(resolved.is_relative_to(root) for root in roots):
        log.warning("Вложение отклонено (путь вне базы знаний): %s", raw)
        return None
    allowed = IMAGE_SUFFIXES if attachment.type == "image" else DOCUMENT_SUFFIXES
    if resolved.suffix.lower() not in allowed:
        log.warning("Вложение отклонено (недопустимый тип %s): %s", resolved.suffix, raw)
        return None
    return resolved
