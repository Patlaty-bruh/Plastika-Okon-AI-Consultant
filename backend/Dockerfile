# Backend: Telegram-шлюз (webhook -> очередь -> агент по HTTP -> ответы и вложения).
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt

COPY backend ./backend
# Pydantic-схемы агента переиспользуются как контракт HTTP API (без дублирования моделей).
# Пакет agent в образе — только schemas.py и пустой __init__.py.
COPY agent/schemas.py ./agent/schemas.py
RUN touch ./agent/__init__.py

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && chown -R app:app /app
USER app

# Порт только внутренний (публикуется через docker-compose.yml).
EXPOSE 8000
CMD ["uvicorn", "backend.app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
