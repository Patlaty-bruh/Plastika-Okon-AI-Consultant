# RAG-агент: HTTP-сервис (POST /process, GET /health).
# Веса модели эмбеддингов в образ не входят: кэш HuggingFace подключается томом (HF_HOME).
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/app/.cache/huggingface

WORKDIR /app

COPY requirements.txt .
# CPU-сборка torch: GPU в контейнере не нужна и утяжеляет образ.
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch \
    && pip install --no-cache-dir -r requirements.txt

COPY rag1c ./rag1c
COPY agent ./agent
COPY main.py ./main.py
COPY migrations ./migrations

# Процесс не работает от root: отдельный пользователь и права только на рабочие каталоги.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && mkdir -p /app/data/images /app/logs /app/.cache/huggingface \
    && chown -R app:app /app
USER app

# Документация и изображения в образ не копируются — монтируются томами в docker-compose.yml.
# CLI для обслуживания БД: docker compose run --rm agent python main.py index --all
EXPOSE 8000
CMD ["uvicorn", "agent.api:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
