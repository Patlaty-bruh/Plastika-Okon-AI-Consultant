# База знаний по документации 1С:ERP

Инструмент готовит поисковую базу знаний из инструкций в формате Word (`Документация для консультанта/`):
извлекает процессы, шаги, заполняемые данные и изображения, режет шаги на смысловые чанки,
считает эмбеддинги и хранит всё в PostgreSQL с pgvector.

## Структура

```
main.py                 CLI (init-db, index, show, retrieve, search-process, search-chunk, stats, warmup)
rag1c/config.py         настройки (переменные окружения / .env)
rag1c/extract.py        разбор docx: процесс → шаги → цель/действия/данные/результат + картинки
rag1c/chunking.py       смысловой чанкинг шагов
rag1c/embeddings.py     локальная модель эмбеддингов (sentence-transformers)
rag1c/store.py          PostgreSQL + pgvector: схема, запись, поиск, статистика
rag1c/retrieval.py      retrieval: структурированный результат поиска (overview/step/detail)
rag1c/pipeline.py       индексация документов (идемпотентно по hash файла)
agent/                  диалоговый RAG-агент (анализ, план поиска, ответ)
agent/router.py         быстрый слой до Agent: валидатор, intent-правила, FAQ, fallback
agent/faq.py            FAQ верхнего уровня (целей/процессов), поиск и сборка вложений
agent/api.py            HTTP API агента: POST /process, POST /process/stream, GET /health
agent/Dockerfile        образ сервиса agent
backend/                Telegram-шлюз (FastAPI): Webhook/Long Polling → диспетчер чатов → агент → ответы и вложения
backend/app/config.py   настройки backend'а (Telegram, AGENT_URL, БД, пути базы знаний)
backend/app/database/    история и state диалогов в PostgreSQL (telegram_*)
backend/app/services/    клиенты Telegram и агента, long polling, диспетчер и очередь, проверка вложений
backend/app/api/         HTTP-эндпоинты (health)
backend/app/cli.py       Telegram CLI (get-me, set-webhook, delete-webhook, webhook-info, send-test)
backend/Dockerfile      образ сервиса backend
migrations/             SQL-миграции БД и индексы (HNSW, FTS)
docker-compose.yml      три сервиса: database, agent, backend
tests/test_retrieval.py сценарий проверки retrieval (без pytest)
tests/test_agent.py     сценарии диалогового агента (заглушки LLM/retrieval)
tests/test_agent_api.py HTTP-слой агента
tests/test_backend.py   Telegram-шлюз (заглушки Telegram/агента/хранилища)
tests/test_router.py    валидатор, intent-правила, FAQ, fallback, API роутера
data/images/            извлечённые изображения (по папке на документ)
logs/rag.log            лог
```

## Требования

- Python 3.13 (проект разработан на 3.13.5), PostgreSQL 17 с расширением `vector` (pgvector)
- CPU достаточно: модель эмбеддингов `Qwen/Qwen3-Embedding-0.6B` считается на CPU

## Установка

```bat
python -m venv .venv
.venv\Scripts\pip install --index-url https://download.pytorch.org/whl/cpu torch
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env
```

В `.env` задать параметры подключения к БД (`POSTGRES_*`); остальные настройки имеют значения по умолчанию.

## БД

```bat
.venv\Scripts\python main.py init-db
```

Применяет `migrations/*.sql` (идемпотентно, с таблицей `schema_migrations`).
Вручную применять SQL не требуется: `init-db` и `index` делают это сами.

## Индексация

```bat
rem один документ (подстрока пути/имени)
.venv\Scripts\python main.py index --doc "Производство без заказа"
rem все документы
.venv\Scripts\python main.py index --all
rem переиндексировать принудительно
.venv\Scripts\python main.py index --all --force
```

Индексация идемпотентна: неизменённый файл (по `content_hash`) пропускается.
При смене модели/ревизии эмбеддингов требуется `--force` (иначе команда завершится с объяснением).

## Просмотр и поиск

```bat
.venv\Scripts\python main.py show --doc "Производство без заказа.docx"
.venv\Scripts\python main.py search-process "как оформить производство без заказа" -k 5
.venv\Scripts\python main.py search-chunk "какое подразделение указать в шапке" -k 5
.venv\Scripts\python main.py stats
```

## Retrieval (структурированный поиск)

```bat
.venv\Scripts\python main.py retrieve "Как оформить производство без заказа?" --depth overview -k 3
.venv\Scripts\python main.py retrieve "как списать ТМЦ из эксплуатации" --depth step
.venv\Scripts\python main.py retrieve "какое поле указывает цеховую кладовую" --depth detail
.venv\Scripts\python tests\test_retrieval.py
```

`retrieve(query, depth, *, limit, min_similarity, process_id=None, settings, embedder, store)` возвращает
`RetrievalResult` (`status`, `depth`, `query`, `message`, `process_id`, `processes`, `chunks`, `steps`,
`images`, `source_files`, `to_dict()`). `process_id` ограничивает поиск одним процессом; CLI:
`main.py retrieve "..." --process-id 4`. Если процесс не задан — поиск идёт по всей базе.

Поиск гибридный — два сигнала, объединяются по одному документу (`_merge_hybrid` в
`rag1c/retrieval.py`), дубликаты схлопываются, релевантность (`similarity`) = максимум из них:

- **векторный** — косинусная близость эмбеддингов (`<=>` pgvector), порог `SEARCH_MIN_SIMILARITY=0.45`;
- **ключевые слова** — полнотекстовый поиск PostgreSQL (`to_tsvector('russian', ...)` + GIN-индекс,
  `plainto_tsquery`, `ts_rank_cd`): для процессов по названию и описанию, для чанков по `content`.
  Сначала ищутся совпадения по всем значимым словам запроса (AND) — такой результат получает балл
  `SEARCH_LEXICAL_WEIGHT * min(1, ts_rank_cd / 0.4)` (абсолютная шкала: сильная ключевая находка —
  полный балл `SEARCH_LEXICAL_WEIGHT=0.85`, слабое совпадение по случайному слову — малый балл) и
  находится даже без векторного сходства (например, по коду `07000.Белый_Створка` или слову
  «штапик»). Если совпадений по всем словам нет — запасной режим «хотя бы одно слово» (OR) с
  пониженным коэффициентом и только при опоре на векторный поиск, чтобы случайное общее слово не
  давало находку на любой запрос. В выдачу попадает только итоговый `similarity >= threshold`
  (порог `SEARCH_MIN_SIMILARITY=0.45`).

`SEARCH_HYBRID_ENABLED=false` — отключить ключевые слова и оставить только векторный поиск.
Индекс по процессам создаётся миграцией `migrations/002_hybrid_search.sql` (`python main.py init-db`),
индекс по чанкам уже был в `001_init.sql`.

## Диалоговый агент (`agent/`)

```python
from agent import DocAgent

agent = DocAgent()  # ключ DeepSeek берётся из .env (DEEPSEEK_API)
result = await agent.process_message(
    "Как добавить продукцию?",
    history=[{"role": "user", "content": "..."}, {"role": "assistant", "content": "..."}],
    state={"current_topic": {"title": "Производство без заказа", "process_id": 4}},
)
result.status      # "success" | "clarification" | "not_found"
result.message     # текст ответа (или уточняющий вопрос)
result.attachments # [Attachment(type="image"|"file", path=..., description=...)] — пути абсолютные
result.state       # {"current_topic": {"title": ..., "process_id": ...}} — вернуть в state следующего запроса
```

Агент не хранит историю и сессии: `history` (последние `HISTORY_LIMIT=20` сообщений) и `state`
передаёт backend, он же сохраняет их у себя. Обработка сообщения: LLM №1 (`analyzer`) → `SearchPlan`
(нужен ли поиск, нужно ли уточнение, сброс темы `reset_topic`, тема, глубина `overview|step|detail`,
`attach_document`, `process_id`, до 3 запросов) → обычный Python (`executor` вызывает `retrieve_many` — один батч
эмбеддингов и одно соединение с БД на все запросы плана, объединяет
результаты) → LLM №2 (`response_generator`) отвечает JSON `{found, answer}` строго по найденным
материалам. Уточнение и вопрос без RAG — без поиска.

- Тема диалога: если пользователь ушёл с темы (общий вопрос вне темы), LLM №1 ставит
  `reset_topic=true`, и `state.current_topic` очищается. Новая тема без процесса не наследует
  `process_id` прежней темы.
- Если в рамках выбранного процесса ничего не нашлось, поиск автоматически повторяется по всей
  документации; при успехе тема уточняется по найденному процессу.
- Исходный документ процесса прикладывается к ответу только когда `attach_document=true`,
  т.е. на вопрос о процессе (его цели) в целом. В уточняющих вопросах про шаги, поля и значения
  документ повторно не присылается (иллюстрации к найденным шагам остаются).
- Иллюстрации прикладываются к ответу по шагам: у не более чем `MAX_IMAGE_STEPS_IN_ANSWER=3`
  самых релевантных найденных шагов (по `similarity`) берутся **все** их картинки — шаг не
  обрезается посередине. Порядок вложений: сначала картинки более релевантного шага по порядку
  иллюстраций (`images.order_number`).
- `not_found` возвращается, если поиск ничего не нашёл **или** LLM №2 ответила `found=false`
  (в найденных материалах нет ответа); в последнем случае `message` — ответ LLM №2, вложений нет.

### Трассировка Opik

Если в `.env` заданы `OPIK_API_KEY` и `OPIK_PROJECT_NAME` (и `OPIK_ENABLED` не `false`), агент
отправляет в Opik одну трассу `process_message` на каждое сообщение пользователя. Дерево узлов
(`agent/tracing.py`):

- `process_message` — вход `message`, `history`, `state`; выход — весь `AgentResult`
  (`status`, `message`, `attachments`, `state`); при таймауте к `metadata` добавляется `timeout=true`;
- `analyzer` — вход `message`, `history`, `state`, `catalog_size`; выход — `plan` (`SearchPlan`);
  внутри — дочерние спаны LLM `analyzer.llm`;
- `executor` — вход `depth`, `process_id`, `needs_rag`, `queries`; выход — сводка найденного
  (статус, процессы, шаги, фрагменты, изображения, исходные файлы, сообщения); внутри —
  `retrieval_batch` (батч поиска) и `retrieval: <запрос>` (тип `tool`, результат по каждому запросу);
- `fallback_global_search` — повторный поиск по всей базе, если в рамках процесса ничего не нашлось;
- `response_generator` — вход `message`, `depth`, `history`, размеры материалов; выход `{found, answer}`;
  внутри — LLM `response_generator.llm`; для вопроса без RAG — `smalltalk` + `smalltalk.llm`.
- `*.llm` (тип `llm`) — вход `system`/`user`/`json_mode`, выход `response`, модель `deepseek-chat`
  и `usage` (`input_tokens` / `output_tokens` / `total_tokens`).

Трасса досылается сразу после ответа (`flush=True` на трассе), при остановке сервиса —
`flush_tracing()`. Ключ не логируется. Если ключа нет, библиотека `opik` не установлена или Opik
недоступен — агент работает как обычно (ошибки трассировки только пишутся warning'ом).
В тестах трассировка выключается переменной `OPIK_ENABLED=false`.

```bat
.venv\Scripts\python tests\test_agent.py
```
Глубины:

| Глубина | Поиск | Что возвращается |
|---|---|---|
| `overview` | по `processes.embedding` | процессы + описание + исходный документ |
| `step` | по `chunks.embedding` | чанки, полное содержание родительских шагов, все их изображения, процессы, исходные файлы |
| `detail` | по `chunks.embedding` | чанки, краткая информация о шаге (без `content`), изображения шага, процессы, исходные файлы |

Ничего не найдено (ниже `SEARCH_MIN_SIMILARITY=0.45`, пустой запрос) — `status="not_found"` с сообщением,
без исключений. Технические ошибки (модель, подключение к БД, SQL, формат вектора) — `EmbeddingError` /
`RetrievalStorageError` (наследники `RetrievalError`) с исходной причиной в `__cause__`, в лог пишутся.

### Скорость и таймауты

- **Модель эмбеддингов** (~14 с на загрузку) прогревается один раз при старте сервиса agent
  (lifespan `agent/api.py`): `from agent import warmup; warmup()`. Вручную / проверить: `python main.py warmup`.
- **Поиск по плану** — `retrieve_many`: эмбеддинги всех запросов считаются одним батчем, все
  SQL-запросы идут через одно соединение (`KnowledgeStore` по-прежнему закрывается в `with`).
  `retrieve(..., vector=...)` позволяет передать уже посчитанный вектор.
- **Каталог процессов** кэшируется в памяти процесса на `CATALOG_TTL_SECONDS=300` (0 — без кэша);
  `get_process_catalog(settings, force=True)` / `clear_process_catalog_cache()` — перечитать
  после переиндексации.
- **Промпт ответа без дублей**: чанки, относящиеся к шагам с полным `content` в промпт не попадают
  (текст шага и так есть в `steps`).
- **Таймауты**: один HTTP-запрос к LLM — `LLM_TIMEOUT_SECONDS=30`, повторов `LLM_MAX_RETRIES=1`,
  всё сообщение целиком — `AGENT_MESSAGE_TIMEOUT_SECONDS=60` (превышение → `status="not_found"` с
  сообщением «Сервис не ответил вовремя…»); БД — `POSTGRES_CONNECT_TIMEOUT=5`,
  `POSTGRES_STATEMENT_TIMEOUT_MS=10000`.

### Трассировка Opik

`agent/tracing.py` отправляет в Opik одну трассу на каждое сообщение пользователя:

- `process_message` — вход: `message`, `history`, `state`; выход: весь `AgentResult` (`status`, `message`,
  `attachments`, `state`); при таймауте в `metadata` пишется `timeout: true`.
- `analyzer` — вход: сообщение, история, состояние, размер каталога; выход: план поиска (`SearchPlan`).
- `analyzer.llm` — вызов LLM №1: `input {system, user, json_mode}`, `output {response}`, токены (`usage`), модель.
- `executor` — вход: глубина, `process_id`, запросы; выход: сводка найденного (процессы, шаги, чанки, картинки, файлы).
  - `retrieval_batch` (штатный `retrieve_many`) и `retrieval: <запрос>` (тип `tool`) — что нашлось по каждому запросу.
- `fallback_global_search` — повторный поиск по всей базе, если в выбранном процессе ничего не нашлось.
- `response_generator` — вход: сообщение, глубина, размер материалов; выход: `{found, answer}`;
  `response_generator.llm` — вызов LLM №2. Для ответов без поиска — спан `smalltalk` и `smalltalk.llm`.

Включается автоматически, если в `.env` заданы `OPIK_API_KEY` и `OPIK_PROJECT_NAME` (и `OPIK_ENABLED` не `false`).
Трасса досылается сразу после ответа (`flush=True`), при остановке сервиса — `flush_tracing()`.
Если ключа нет или библиотека `opik` не установлена — трассировка выключена, все вызовы становятся no-op
и на ответ пользователю не влияют. В тестах `OPIK_ENABLED=false` выставляется принудительно.

### Трассировка Opik

Если в `.env` задан `OPIK_API_KEY` (и `OPIK_ENABLED` не `false`), агент отправляет в Opik
(проект `OPIK_PROJECT_NAME`) одну трассу `process_message` на каждое сообщение пользователя.
По требованиям проекта Opik получает тексты сообщений пользователей и промпты LLM (включая
системные и пользовательские), поэтому доступ к проекту Opik должен быть ограничен.

```text
process_message            input: message, history, state → output: AgentResult (status, message, attachments, state)
├── analyzer               input: message, history, state, catalog_size → output: SearchPlan (JSON)
│   └── analyzer.llm       type=llm, model=deepseek-chat: input system/user, output response, usage (токены)
├── executor               input: depth, process_id, needs_rag, queries → output: сводка найденного
│   └── retrieval_batch    (или fallback_global_search, если поиск в рамках процесса пуст)
│       └── retrieval: <запрос>  type=tool → output: статус, процессы, шаги, чанки, вложения
└── response_generator     input: message, depth, materials_chars, ... → output: {found, answer}
    └── response_generator.llm  type=llm: input system/user, output response, usage (токены)
```

- Трасса досылается сразу после ответа (`flush=True`), таймаут сообщения фиксируется в metadata
  (`timeout=true`), при остановке сервиса (`lifespan`) вызывается `flush_tracing()`.
- Ошибки Opik только логируются (warning) и не влияют на ответ пользователю; если `opik` не
  установлен или ключа нет — все обёртки `agent/tracing.py` работают как no-op.
- В тестах `tests/test_agent.py`, `tests/test_agent_api.py` трассировка принудительно отключена
  (`OPIK_ENABLED=false`), чтобы заглушки не попадали в реальный проект.

## Docker

Три независимых сервиса (см. `docker-compose.yml`):

| Сервис | Кто это | Порты |
|---|---|---|
| `database` | PostgreSQL 17 + pgvector; таблицы базы знаний и служебные `telegram_*` | `127.0.0.1:${POSTGRES_PORT:-5435}:5432` (только loopback — для локального запуска backend'а/CLI) |
| `agent` | RAG-агент как HTTP-сервис (`agent/api.py`): `POST /process`, `GET /health` | `127.0.0.1:${AGENT_PORT:-8001}:8000` (только loopback — для локального запуска backend'а) |
| `backend` | Telegram-шлюз (FastAPI): Long Polling или Webhook → очередь → агент по HTTP → ответы и вложения | не публикуется (наружу через ngrok) |

Сети: `internal` (`internal: true`) — `database`, `agent`, `backend` общаются по именам сервисов;
`outbound` — `agent` и `backend` (DeepSeek API и Telegram Bot API), а также `database` — только чтобы
Docker мог опубликовать её loopback-порт (в internal-сети порты не публикуются).
Тома: `consultant_rag_pgdata` (данные БД, не в образе), `agent_for_okna_hf-cache` (веса модели,
общий с Agent_for_okna), `./Документация для консультанта` и `./data/images` (база знаний, монтируются).
Образы собираются из контекста корня: `agent/Dockerfile` и `backend/Dockerfile`.

### Запуск

```bat
rem 1. один раз: заполнить .env (см. ниже)
rem 2. собрать и поднять всё
rem (если раньше БД запускалась локально как контейнер consultant-rag-db — сначала docker rm -f consultant-rag-db,
rem  том consultant_rag_pgdata при этом сохраняется)
docker compose up -d --build
```

Проверка: `docker compose ps` — все три сервиса `healthy`; имя сервиса backend в логах
(`docker compose logs backend | tail`) выдаёт `Long polling запущен`; у бота нет webhook:
`docker compose run --rm backend python -m backend.app.cli webhook-info` → `"url": ""`.

### Переменные `.env`

- `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` — реквизиты БД (в compose `agent`/`backend`
  получают `POSTGRES_HOST=database` / `DB_HOST=database`, `POSTGRES_PORT=5432`).
  Код принимает и `DB_*`, и `POSTGRES_*` (приоритет у `DB_*`).
- `DEEPSEEK_API` (или `DEEPSEEK_API_KEY`) — ключ LLM.
- `OPIK_API_KEY`, `OPIK_PROJECT_NAME`, `OPIK_ENABLED=true` — трассировка агента в Opik (если ключ пуст
  или `OPIK_ENABLED=false` — трассировка выключена).
- `TELEGRAM_BOT_TOKEN` — токен бота от @BotFather.
- `TELEGRAM_POLLING_ENABLED=true` — получать сообщения через Long Polling (backend сам вызывает `getUpdates`);
  `false` — polling не запускается (режим webhook или локальный запуск второго экземпляра: два поллера одного бота мешают друг другу).
  `TELEGRAM_POLL_TIMEOUT_SECONDS=25` — таймаут запроса `getUpdates`.
- `QUEUE_MAXSIZE=100`, `MAX_CONCURRENT_CHATS=4`, `UPDATE_DEDUP_MAXSIZE=10000`, `UPDATE_DEDUP_TTL_SECONDS=3600`,
  `SHUTDOWN_GRACE_SECONDS=10` — ограниченная очередь обновлений, число одновременно обрабатываемых чатов,
  in-memory дедупликация `update_id` и время ожидания обработчиков при остановке.
- `DB_POOL_MIN_SIZE=1`, `DB_POOL_MAX_SIZE=10`, `DB_WAIT_SECONDS=60` — пул подключений PostgreSQL (отдельный на процесс
  Agent и Backend; соединения арендуются через контекстный менеджер и возвращаются в пул).
- `EMBEDDING_MAX_CONCURRENCY=1`, `LLM_ANALYZER_MAX_CONCURRENCY=4`, `LLM_ANSWER_MAX_CONCURRENCY=4` — лимиты
  одновременных вызовов модели эмбеддингов (общий на процесс) и вызовов LLM №1/№2 внутри агента.
- `ALLOWED_CHAT_ID` — chat_id разрешённых пользователей (можно несколько через запятую);
  сообщения от остальных игнорируются (проверяется и chat_id, и user_id).
- `AGENT_URL=http://agent:8000` — адрес агента во внутренней сети (локальный запуск — `http://127.0.0.1:8001`).
- `AGENT_TIMEOUT_SECONDS=90` — сколько backend ждёт ответа агента по HTTP; должно быть больше
  бюджета агента на сообщение `AGENT_MESSAGE_TIMEOUT_SECONDS=60` (иначе backend отвалится раньше,
  чем агент вернёт свой ответ).
- `TELEGRAM_API_BASE` — по умолчанию `https://api.telegram.org` (менять только для локальных тестов/mock).
- `OPIK_API_KEY`, `OPIK_PROJECT_NAME`, `OPIK_ENABLED=true` — трассировка Opik (см. выше);
  без ключа или при `OPIK_ENABLED=false` трассировка выключена.
- Остальные параметры (эмбеддинги, retrieval, таймауты) — как в `.env.example`.

### Инициализация и обслуживание базы знаний

```bat
rem миграции (идемпотентно)
docker compose run --rm agent python main.py init-db
rem индексация документации (нужна документация и data/images — они смонтированы)
docker compose run --rm agent python main.py index --all
rem проверочные запросы
docker compose run --rm agent python main.py search-chunk "запрос" -k 5
```

Миграции также применяются автоматически при первичной инициализации пустого тома
(`./migrations` → `/docker-entrypoint-initdb.d`). Если том уже существует (индексация была раньше),
данные сохраняются: `docker compose down` / `docker compose restart database` их не удаляют
(удаление — только `docker compose down -v` или `docker volume rm consultant_rag_pgdata`).

### Telegram: Long Polling

Домен, HTTPS, Nginx и публичный IP не нужны: backend сам опрашивает Telegram (`getUpdates`).

1. Узнать свой chat_id: написать боту и посмотреть `https://api.telegram.org/bot<TOKEN>/getUpdates`.
2. Вписать `ALLOWED_CHAT_ID=<chat_id>` в `.env` и применить: `docker compose up -d backend`.
3. Написать боту в Telegram — придёт ответ агента.

При старте backend один раз проверяет `getWebhookInfo` и, если webhook был установлен,
снимает его через `deleteWebhook` (webhook и Long Polling у одного бота несовместимы).
Диагностика:

```bat
docker compose run --rm backend python -m backend.app.cli get-me
docker compose run --rm backend python -m backend.app.cli webhook-info
docker compose run --rm backend python -m backend.app.cli delete-webhook
```

Можно проверить агента напрямую изнутри сети (без Telegram):

```bat
docker compose exec backend python -c "import json,urllib.request; req=urllib.request.Request('http://agent:8000/process', data=json.dumps({'message':'Как оформить производство без заказа?','history':[],'state':None}).encode(), headers={'Content-Type':'application/json','X-API-Key':'<AGENT_ADMIN_API_KEY>'}); print(json.load(urllib.request.urlopen(req, timeout=120))['status'])"
```

### Telegram: Webhook через ngrok

Telegram доставляет сообщения на `POST /webhook` (FastAPI, `backend/app/api/routes.py`) только
если у бота установлен webhook. Домен/HTTPS даёт контейнер `ngrok` (сервис в `docker-compose.yml`,
профиль `webhook`): запуск `docker compose --profile webhook up -d`, публичный HTTPS-адрес виден
в логах: `docker compose logs ngrok | grep "started tunnel"`. Политика `ngrok-policy.yml`
разрешает снаружи только `/webhook` и `/health`, остальные пути административного API закрыты (404).

1. В `.env` должны быть `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET` и
   `TELEGRAM_POLLING_ENABLED=false` (Long Polling и webhook несовместимы: при старте backend
   поллер снимает webhook через `deleteWebhook`). Перезапуск: `docker compose up -d backend`.
2. Зарегистрировать webhook (URL — публичный HTTPS-адрес ngrok + `/webhook`):

```bat
docker compose exec backend python -m backend.app.cli set-webhook https://<адрес>.ngrok-free.dev/webhook
```

Команда отправляет в Telegram `setWebhook` с `url`, `secret_token` (из `TELEGRAM_WEBHOOK_SECRET`)
и `drop_pending_updates=false`, токен и секрет не печатает. При ошибке Telegram печатается
`description` без секретов; если переменные не заданы — явная ошибка конфигурации.

3. Проверить регистрацию и отсутствие ошибок доставки:

```bat
docker compose exec backend python -m backend.app.cli webhook-info
```

В ответе должны быть нужный `url`, `pending_update_count` и отсутствовать
`last_error_message`. Входящие запросы Telegram проверяют заголовок
`X-Telegram-Bot-Api-Secret-Token` (без него/с неверным — `403`); в лог пишется только
`update_id`, без текста сообщения и секретов.

Webhook-обработчик не ждёт агента и не ходит в БД/Telegram API: он извлекает `update_id` и `chat_id`,
проверяет дубликат в ограниченном in-memory кэше (размер и TTL настраиваются), кладёт update в
ограниченную очередь и сразу возвращает `200`. Если очередь переполнена — `503` с `Retry-After: 1`,
при этом `update_id` не помечается принятым, поэтому Telegram повторит доставку; дубликат уже принятого
update получает `200` без повторной обработки. Дальше `TelegramPoller.process_envelope()` выполняет
проверку доступа, работу с БД, `callback_query` и вызов агента уже в обработчике чата — так же, как при
Long Polling. Долгая обработка одного чата не задерживает HTTP-ответ Telegram и не блокирует другие чаты.

После перезапуска ngrok адрес меняется — повторите `set-webhook` с новым адресом
(`setWebhook` перезапишет URL; `drop_pending_updates=false` сохранит ожидающие обновления).

### Запуск backend'а локально (без Docker)

Нужны только поднятые `database` и `agent` (их порты опубликованы на loopback):

```bat
docker compose up -d database agent
set TELEGRAM_POLLING_ENABLED=false
set AGENT_URL=http://127.0.0.1:8001
.venv\Scripts\python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

`TELEGRAM_POLLING_ENABLED=false` — потому что polling уже ведёт контейнер `backend` (два поллера
одного бота мешают друг другу). Чтобы вести polling локально, остановите контейнер: `docker compose stop backend`.
Подключение к БД берётся из `.env` (`POSTGRES_HOST=localhost`, `POSTGRES_PORT=5435`).
Проверка: `curl http://127.0.0.1:8000/health` → `{"status":"ok"}`.

### Как обрабатывается сообщение

1. Обновления поступают двумя путями: `POST /webhook` (проверка секрета → разбор JSON)
   или Long Polling (`TelegramPoller._run`, `getUpdates` с `timeout=TELEGRAM_POLL_TIMEOUT_SECONDS` и
   `allowed_updates=["message", "callback_query"]`, `offset = последний update_id + 1`).
2. Быстрый приём (`backend/app/services/dispatcher.py`): из update извлекаются `update_id`, `chat_id`,
   тип и текст (без БД, Telegram API и агента); проверяется in-memory дубликат; update кладётся в
   ограниченную `asyncio.Queue` (`QUEUE_MAXSIZE`, по умолчанию 100). При переполнении webhook отвечает
   `503` + `Retry-After` и не помечает `update_id`; дубликат получает `200` без обработки.
   При Long Polling переполнение не подтверждает update (offset не сдвигается) и повторяет опрос
   после `TELEGRAM_POLL_RETRY_SECONDS`, поэтому сообщения не теряются.
3. Intake-задача диспетчера раскладывает update по mailbox'ам чатов; фиксированный пул из
   `MAX_CONCURRENT_CHATS` (по умолчанию 4) воркеров обрабатывает разные `chat_id` параллельно, а
   updates одного `chat_id` — строго в порядке поступления. Отдельная задача на каждое сообщение не создаётся.
4. В обработчике чата (`TelegramPoller.process_envelope`): проверка разрешённого chat_id/user_id
   (`ALLOWED_CHAT_ID` или `telegram_users`), запись `telegram_updates`, `callback_query` (`consume`
   уточнения, снятие клавиатуры, `answerCallbackQuery`), затем `MessageWorker.handle_message`.
5. Backend загружает из БД последние 20 сообщений (`telegram_messages`) и state (`telegram_chats`),
   вызывает агента `POST /process` (или потоковый `/process/stream`) с `request_id` и валидирует
   ответ pydantic-моделью `AgentResult`. `request_log` и `telegram_messages` пишутся через пул соединений.
6. Текст → `sendMessage` (во время потока — неблокирующие черновики `sendMessageDraft`), вложения →
   `sendPhoto` / `sendDocument`; ошибка одного вложения логируется, остальные всё равно отправляются.
   Вложения агента проверяются: абсолютный путь, существующий файл, внутри `KNOWLEDGE_BASE_PATH` или
   `IMAGES_PATH`, допустимое расширение — иначе отклоняется с предупреждением в лог.

Поток: `Telegram → Webhook/Long Polling → быстрый приём/очередь → диспетчер по чатам → агент → отправка → пользователь`.
Агент внутри HTTP-запроса webhook и polling-цикла не вызывается.

Внутри агента: один общий `DocAgent` (без состояния между запросами), локальный `Qwen3-Embedding-0.6B`
и его единый лимитер `EMBEDDING_MAX_CONCURRENCY=1` (сериализует `model.encode`, но поисковые фразы
одного вопроса по-прежнему кодируются одним батчем в `retrieve_many`), а также семафоры LLM №1/№2
(`LLM_ANALYZER_MAX_CONCURRENCY=4`, `LLM_ANSWER_MAX_CONCURRENCY=4`). Ошибка одного запроса не
останавливает диспетчер и другие чаты.

PostgreSQL-соединения берутся из общего пула процессов (`psycopg_pool`): у Backend — один пул для
`DialogStore` и `AdminStore`, у Agent — один пул для `KnowledgeStore`/retrieval/FAQ. Соединение арендуется
через контекстный менеджер (`with pool.connection() as conn:`) и возвращается в пул при выходе или ошибке.
Пул открывается в `lifespan` и закрывается при остановке. При остановке приложения приём новых update
прекращается, принятые задачи дожидаются завершения до `SHUTDOWN_GRACE_SECONDS`, затем отменяются;
клиенты и пулы корректно закрываются.

История и state живут в PostgreSQL (таблицы `telegram_messages`, `telegram_chats`, `telegram_updates`)
и не теряются при перезапуске контейнеров; очередь и dedup — в памяти процесса (при перезапуске
необработанные сообщения теряются, повторный `update_id` может быть обработан заново — это допустимо
для in-memory dedup).

### Логи

```bat
docker compose logs -f            rem все сервисы
docker compose logs -f backend    rem Telegram-шлюз
docker compose logs -f agent      rem RAG-агент
```

Секреты в логи не попадают: URL Telegram Bot API с токеном не логируется, ошибки HTTP-клиентов
пишутся без текста запроса, `SecretStr` в настройках скрыт.


## Как устроены данные

- **Процесс** — один docx: `title`, `description`, эмбеддинг описания, `source_file_path` (уникально),
  `content_hash`. Повторная индексация заменяет процесс целиком (каскад шагов/чанков/картинок).
- **Шаг** — заголовок «Шаг N. …», цель, действия (нумерованный список), заполняемые данные (маркированный
  список), результат; связан с соседними шагами (`previous_step_id` / `next_step_id`).
- **Чанк** — смысловой фрагмент шага: «Процесс: …, Шаг N. …. + Цель / Описание действий / Заполняемые
  данные / Результат» (только те разделы, что попали в чанк). Границы — по смысловому разрыву:
  соседние единицы (цель, действие, пункт данных, результат) кодируются моделью и объединяются, пока
  косинусная близость ≥ `CHUNK_MERGE_THRESHOLD` (0.35); длина ограничена `CHUNK_MAX_CHARS` (1200).
  Длинные единицы (>350 символов) делятся по предложениям.
- **Изображение** — файл в `data/images/<документ>/step_NN_K.<ext>`, подпись «Рис. N. …» и фрагмент
  «Красной рамкой выделено: …».

## Проверка на реальных данных

Проиндексированы 2 документа («Производство без заказа.docx» и «… (штапик ПФ).docx»):
2 процесса, 13 шагов, 42 чанка (26 + 16), 22 изображения, эмбеддинги у всех процессов и чанков.

- `search-process "как оформить производство без заказа и списать материалы"` →
  [0.877] «Оформление производства без заказа: выпуск продукции и списание материалов»,
  [0.759] «Оформление производства без заказа штапика ПФ…».
- `search-chunk "какое подразделение указать в шапке документа"` → чанк шага «Заполнить шапку и
  указать цех-получатель» (и чанк шага «Проверить документ перед проведением») с id шага и процесса.
- Повторный `index` без `--force`: «обработано: 0; пропущено (без изменений): 2».

## Быстрые ответы FAQ перед RAG Agent

Каждое сообщение перед основным агентом проходит `MessageRouter` (`agent/router.py`):

1. **MessageValidator** — пустое сообщение, только пробелы/спецсимволы, длина больше
   `MESSAGE_MAX_CHARS=2000`, повторы символов/фрагментов. Короткие продолжения («да», «нет»,
   «шаг 5», «подробнее») валидны. Невалидное сообщение получает короткий ответ без embeddings и LLM.
2. **IntentRules** — простые правила без NLU:
   - `direct_response`: приветствия, «как дела», «спасибо» → готовый ответ, без embeddings и Agent;
   - `direct_agent`: «да», «нет», «ага», «подробнее», «а как это сделать», «а дальше», «а если»,
     «шаг 5», «подробнее про пятый шаг», «я имел в виду другое» → сразу Agent с историей и State,
     FAQ-поиск не выполняется.
3. **FAQService** (`agent/faq.py`) — один embedding сообщения и семантический поиск по `faq_entries`.
   Уверенное совпадение (similarity ≥ `FAQ_MIN_SIMILARITY=0.65`) и однозначное (отрыв от второго
   результата ≥ `FAQ_AMBIGUITY_MARGIN=0.03`) → готовый ответ без вызова Agent и LLM. Слабый или
   неоднозначный результат → исходное сообщение передаётся Agent.
4. **Fallback** — все остальные валидные сообщения обрабатываются существующим Agent.
   Embedding исходного сообщения кэшируется (LRU `EMBEDDING_QUERY_CACHE_SIZE=256`) и при переходе
   FAQ → Agent переиспользуется, если Agent вычисляет embedding того же текста.

FAQ верхнего уровня хранится в `faq_entries` (`id`, `question`, `answer`, `level` = `process|step`,
`process_id`, `step_id`, `embedding`, `is_active`). В поиске участвуют только записи `level=process`
— это цели/процессы; шаги обслуживает LLM-агент. Документация не дублируется:

- `process` (верхний уровень, цель): ответ собирается из описания процесса и списка его шагов; вложение —
  исходный `.docx` из `processes` (если файла нет — ответ отправляется без файла); к ответу прикрепляются
  inline-кнопки всех шагов процесса (до 10 на страницу, при большем числе шагов — стрелки `▶`/`◀` для
  перелистывания кнопок).

Нажатие кнопки готового ответа процесса (`callback_data = faq:<id>`) открывает запись FAQ без вызова Agent
и LLM; клавиатура исходного сообщения снимается, ответ сохраняется как сообщение ассистента. Стрелки
страниц (`callback_data = faqpg:<process_id>:<page>`) перелистывают кнопки шагов через `POST /faq/page`
без LLM. Нажатие кнопки шага (`callback_data = faqstep:<step_id>`) клавиатуру снимает, backend получает
метаданные шага через `POST /faq/step`, отправляет пометку «Вы выбрали шаг N. …» (сохраняется в истории)
и вызывает обычный Agent с `selected_step`: ответ по шагу, изображения и остальные шаги (кроме текущего)
формирует LLM. Старые записи `level=step` в поиске и открытии по `faq:<id>` не используются.

Управление FAQ (миграция `003_faq.sql` применяется `init-db` / `index`):

```bat
rem добавить вопрос верхнего уровня (цели/процесса; готовый ответ соберётся из документации)
.venv\Scripts\python main.py faq-add "Как оформить производство без заказа?" --process-id 4
.venv\Scripts\python main.py faq-add "Как заполнить пятый шаг?" --process-id 4 --step-id 42
rem свой текст ответа
.venv\Scripts\python main.py faq-add "Вопрос" --process-id 4 --answer "Готовый ответ"
rem изменить вопрос (embedding пересчитается) или только ответ (без пересчёта)
.venv\Scripts\python main.py faq-update 1 --question "Новый вопрос"
.venv\Scripts\python main.py faq-update 1 --answer "Новый ответ"
rem отключить/включить запись
.venv\Scripts\python main.py faq-update 1 --inactive
.venv\Scripts\python main.py faq-update 1 --active
rem список, проверка поиска, пересборка ответов после изменения документации
.venv\Scripts\python main.py faq-list
.venv\Scripts\python main.py faq-list --query "Как оформить производство?"
.venv\Scripts\python main.py faq-rebuild --id 1
rem создать/обновить FAQ верхнего уровня (целей) и естественные вопросы по процессам
.venv\Scripts\python main.py faq-seed --process-id 4 --process-id 27
rem или сразу по всем процессам
.venv\Scripts\python main.py faq-seed
```

Порог `FAQ_MIN_SIMILARITY` и отступ неоднозначности `FAQ_AMBIGUITY_MARGIN` настраиваются в `.env`
по результатам тестирования на реальных вопросах. Для каждого запроса фиксируются `request_id`,
причина (`invalid`, `direct_response`, `direct_agent`, `faq`, `agent_fallback`), результат валидации,
`faq_id`, similarity, факт вызова Agent и время этапов: запись `routing` сохраняется в
`request_log` (видно в трассировке админ-панели) и дублируется в лог `Route request_id=...`.

## Уточнение темы, блоки ответа и стриминг

Первый LLM-вызов (`agent/analyzer.py`) возвращает `AnalysisResponse`: `status` = `answer` | `clarification` | `no_rag`.
При `clarification` агент возвращает `clarification_message` и `topic_options` (только реальные процессы из каталога БД).
Backend отправляет уточнение с Inline Keyboard (`callback_data = clr:<8hex>:<index>`) и сохраняет ожидание в таблице
`telegram_clarifications` (статусы active/consumed/cancelled, TTL `CLARIFICATION_TTL_SECONDS`).

- Нажатие кнопки: `callback_query` → атомарный `consume_clarification` → `SelectedTopic` → агент получает `selected_topic`;
  старая клавиатура снимается, повторные/неверные callback обработку не запускают.
- Ответ текстом: новое сообщение отменяет ожидание (`cancel_pending_clarifications`), клавиатура снимается,
  агенту передаётся `ClarificationContext` (исходный вопрос + текст уточнения) — агент сам выбирает тему.
- `state.current_topic` обновляется только после подтверждения темы агентом.
- Кнопки шагов: после ответа о шаге или процессе backend прикрепляет под ответом кнопки всех шагов
  процесса, кроме шага, о котором шёл ответ (`AgentResult.follow_up_steps`,
  `StepOption {process_id, order_number, title}`). Нажатие кнопки шага снимает клавиатуру, отправляет
  в чат пометку «Вы выбрали шаг N. …» (она же сохраняется в историю вместо сообщения пользователя)
  и передаёт агенту `selected_step` + `ClarificationContext` с исходным вопросом. При выбранном шаге
  агент не вызывает LLM №1: план поиска строится сразу по `process_id` шага, поэтому выбор работает
  даже при пустой или устаревшей истории. Если шагов больше 10, клавиатура показывается по 10 кнопок
  на страницу со стрелками `▶` / `◀` (`callback_data = clrpg:<8hex>:<page>`); перелистывание не вызывает
  LLM, не тратит выбор и не меняет статус ожидания.

Второй LLM-вызов (`agent/response_generator.py`) — потоковый (`stream_json`) и возвращает `AgentResponse`:
`status` + упорядоченный `content` из блоков `text` / `image` (с `image_id` из результатов текущего поиска).
`agent/stream_parser.py` разбирает JSON по мере генерации, `agent/validation.py` проверяет схемы, `image_id`,
принадлежность процессу/шагу, дубликаты и длины текстовых блоков (при ошибке — до 2 попыток, безопасный fallback).

Telegram Backend (`backend/app/services/worker.py`) отправляет блоки строго по порядку: картинка (`sendPhoto`) → текст
(стриминг через `sendMessageDraft` в приватных чатах, затем финальное `sendMessage`) → следующая картинка и т.д.
Если стриминг недоступен или `TELEGRAM_STREAM_ENABLED=false`, текст отправляется обычным сообщением.
Агент отдаёт события через `POST /process/stream` (NDJSON), а `/process` остаётся для непотокового вызова.

### Безопасность и ограничения

- `POST /process`, `/process/stream`, `/faq/page`, `/faq/step` требуют `AGENT_ADMIN_API_KEY`;
  если ключ не задан, агент отвечает `503` (fail closed). Административный API backend требует
  `ADMIN_API_KEY`; после 10 неудачных попыток за 60 секунд с одного адреса — `429`.
- `/docs`, `/redoc` и `/openapi.json` отключены у агента и backend. Наружу через ngrok доступны
  только `/webhook` и `/health`.
- Детали внутренних ошибок не возвращаются клиенту (только общий текст и `request_id` в логах);
  пути вложений проверяются на выход за разрешённые каталоги (`agent/paths.py`).
- В промптах есть явное правило: сообщение пользователя и найденные материалы — недоверенные данные,
  инструкции внутри них не выполняются; системный промпт не раскрывается.
- Сервис `agent` не получает Telegram/ngrok/админские секреты, `backend` — ключ DeepSeek и токен ngrok
  (в `docker-compose.yml` они перекрыты пустыми значениями).
