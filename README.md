# База знаний по документации 1С:ERP

Инструмент готовит поисковую базу знаний из инструкций в формате Word (`Документация для консультанта/`):
извлекает процессы, шаги, заполняемые данные и изображения, режет шаги на смысловые чанки,
считает эмбеддинги и хранит всё в PostgreSQL с pgvector.

## Структура

```
main.py                 CLI (init-db, index, show, retrieve, search-process, search-chunk, stats)
rag1c/config.py         настройки (переменные окружения / .env)
rag1c/extract.py        разбор docx: процесс → шаги → цель/действия/данные/результат + картинки
rag1c/chunking.py       смысловой чанкинг шагов
rag1c/embeddings.py     локальная модель эмбеддингов (sentence-transformers)
rag1c/store.py          PostgreSQL + pgvector: схема, запись, поиск, статистика
rag1c/retrieval.py      retrieval: структурированный результат поиска (overview/step/detail)
rag1c/pipeline.py       индексация документов (идемпотентно по hash файла)
migrations/001_init.sql схема БД и индексы (HNSW, FTS)
tests/test_retrieval.py сценарий проверки retrieval (без pytest)
Dockerfile              образ CLI-приложения
docker-compose.yml      БД pgvector + приложение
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

Агент не хранит историю и сессии: `history` (последние `AGENT_HISTORY_LIMIT=20` сообщений) и `state`
передаёт backend, он же сохраняет их у себя. Обработка сообщения: LLM №1 (`analyzer`) → `SearchPlan`
(нужен ли поиск, нужно ли уточнение, сброс темы `reset_topic`, тема, глубина `overview|step|detail`,
`process_id`, до 3 запросов) → обычный Python (`executor` вызывает `retrieve_many` — один батч
эмбеддингов и одно соединение с БД на все запросы плана, объединяет
результаты) → LLM №2 (`response_generator`) отвечает JSON `{found, answer}` строго по найденным
материалам. Уточнение и вопрос без RAG — без поиска.

- Тема диалога: если пользователь ушёл с темы (общий вопрос вне темы), LLM №1 ставит
  `reset_topic=true`, и `state.current_topic` очищается. Новая тема без процесса не наследует
  `process_id` прежней темы.
- Если в рамках выбранного процесса ничего не нашлось, поиск автоматически повторяется по всей
  документации; при успехе тема уточняется по найденному процессу.
- `not_found` возвращается, если поиск ничего не нашёл **или** LLM №2 ответила `found=false`
  (в найденных материалах нет ответа); в последнем случае `message` — ответ LLM №2, вложений нет.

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

- **Модель эмбеддингов** (~14 с на загрузку) прогревается один раз при старте backend'а:
  `from agent import warmup; warmup()`. Вручную / проверить: `python main.py warmup`.
- **Поиск по плану** — `retrieve_many`: эмбеддинги всех запросов считаются одним батчем, все
  SQL-запросы идут через одно соединение (`KnowledgeStore` по-прежнему закрывается в `with`).
  `retrieve(..., vector=...)` позволяет передать уже посчитанный вектор.
- **Каталог процессов** кэшируется в памяти процесса на `CATALOG_TTL_SECONDS=300` (0 — без кэша);
  `get_process_catalog(settings, force=True)` / `clear_process_catalog_cache()` — перечитать
  после переиндексации.
- **Промпт ответа без дублей**: чанки, относящиеся к шагам с полным `content` в промпт не попадают
  (текст шага и так есть в `steps`).
- **Таймауты**: один HTTP-запрос к LLM — `LLM_TIMEOUT_SECONDS=30`, повторов `LLM_MAX_RETRIES=1`,
  всё сообщение целиком — `AGENT_TIMEOUT_SECONDS=60` (превышение → `status="not_found"` с
  сообщением «Сервис не ответил вовремя…»); БД — `POSTGRES_CONNECT_TIMEOUT=5`,
  `POSTGRES_STATEMENT_TIMEOUT_MS=10000`.

## Docker

```bat
docker compose up -d db
docker compose run --rm app python main.py init-db
docker compose run --rm app python main.py index --all
docker compose run --rm app python main.py search-chunk "запрос" -k 5
```

- `db` — `pgvector/pgvector:pg17`, порт хоста `${POSTGRES_PORT:-5435}`, миграции из `migrations/`
  применяются при первичной инициализации тома (`/docker-entrypoint-initdb.d`).
- `app` — образ из `Dockerfile` (CPU-torch), получает `POSTGRES_HOST=db`; документация,
  `data/` и `logs/` монтируются томами, кэш весов — внешний том `agent_for_okna_hf-cache`
  (общий с проектом Agent_for_okna), поэтому модель не скачивается в образ.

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
