# CLI-приложение RAG-базы знаний по документации 1С:ERP.
# Образ не содержит весов модели: кэш HuggingFace подключается томом (HF_HOME).
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/app/.cache/huggingface

WORKDIR /app

COPY requirements.txt .
# CPU-сборка torch: GPU в контейнере не нужна и утяжеляет образ.
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch \
    && pip install --no-cache-dir -r requirements.txt

COPY . .

# По умолчанию — применение миграций; индексация и поиск запускаются явной командой:
#   docker compose run --rm app python main.py index --all
#   docker compose run --rm app python main.py search-chunk "запрос"
CMD ["python", "main.py", "init-db"]
