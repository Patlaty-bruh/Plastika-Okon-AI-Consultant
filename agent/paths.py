"""Безопасное разрешение путей к файлам документации и изображениям."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import AbstractSet

log = logging.getLogger(__name__)


def safe_path(
    root: Path,
    value: str | Path,
    *,
    suffixes: AbstractSet[str] | None = None,
    must_exist: bool = True,
) -> Path | None:
    """Вернуть существующий файл внутри root или None (traversal/symlink наружу отклоняются)."""
    raw = str(value or "").strip()
    if not raw:
        return None
    root_resolved = Path(root).resolve()
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root_resolved / candidate
    try:
        resolved = candidate.resolve(strict=must_exist)
    except (OSError, RuntimeError):
        return None
    if must_exist and not resolved.is_file():
        return None
    if not must_exist and resolved.exists() and not resolved.is_file():
        return None
    if not resolved.is_relative_to(root_resolved):
        log.warning("Путь отклонён: файл вне разрешённого каталога")
        return None
    if suffixes is not None and resolved.suffix.lower() not in suffixes:
        log.warning("Путь отклонён: недопустимый тип файла %s", resolved.suffix)
        return None
    return resolved
