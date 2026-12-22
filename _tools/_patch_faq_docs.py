from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def patch(rel: str, old: str, new: str) -> None:
    path = ROOT / rel
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    old = old.replace("\r\n", "\n")
    new = new.replace("\r\n", "\n")
    count = text.count(old)
    if count != 1:
        raise SystemExit(f"PATCH FAIL {rel}: expected 1 match, got {count}\n{old[:400]}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    print("OK", rel)


patch(
    "backend/app/database/admin_store.py",
    '''            if column in ("stages", "routing"):
                from psycopg.types.json import Jsonb

                value = Jsonb(value if value is not None else ([] if column == "stages" else None))
            values.append(value)
''',
    '''            if column == "stages":
                from psycopg.types.json import Jsonb

                value = Jsonb(value or [])
            elif column == "routing":
                from psycopg.types.json import Jsonb

                value = Jsonb(value) if value is not None else None
            values.append(value)
''',
)

patch(
    "tests/test_backend.py",
    '''            store = FakeStore()
            telegram = FakeTelegram()
            agent = FakeStreamAgent(lambda msg, hist, state, topic, clar: _stream_events(
                [], state=state,
            ))

            async def handler(msg, hist, state, topic, clar):
''',
    '''            store = FakeStore()
            telegram = FakeTelegram()

            async def handler(msg, hist, state, topic, clar):
''',
)
patch(
    "tests/test_backend.py",
    '''            from backend.app.services.polling import new_request_id
            from backend.app.services.requests import RequestRecord, utcnow
''',
    '''            from backend.app.services.requests import RequestRecord, utcnow
''',
)

patch(
    ".env.example",
    '''SEARCH_HYBRID_ENABLED=true
SEARCH_LEXICAL_WEIGHT=0.85

LOG_LEVEL=INFO
''',
    '''SEARCH_HYBRID_ENABLED=true
SEARCH_LEXICAL_WEIGHT=0.85

# Быстрые ответы FAQ до вызова RAG Agent.
# FAQ_MIN_SIMILARITY — порог уверенного совпадения с вопросом FAQ;
# FAQ_AMBIGUITY_MARGIN — минимальный отрыв лидера от второго результата (иначе запрос уйдёт в Agent).
FAQ_ENABLED=true
FAQ_MIN_SIMILARITY=0.65
FAQ_AMBIGUITY_MARGIN=0.03
FAQ_SEARCH_LIMIT=5
# LRU-кэш эмбеддингов запросов: исходный вопрос FAQ→Agent повторно не кодируется.
EMBEDDING_QUERY_CACHE_SIZE=256
# Валидатор сообщений: максимальная длина и допустимый повтор одного символа.
MESSAGE_MAX_CHARS=2000
MESSAGE_MAX_REPEAT_RUN=8

LOG_LEVEL=INFO
''',
)

patch(
    "README.md",
    '''agent/                  диалоговый RAG-агент (анализ, план поиска, ответ)
agent/api.py            HTTP API агента: POST /process, GET /health
''',
    '''agent/                  диалоговый RAG-агент (анализ, план поиска, ответ)
agent/router.py         быстрый слой до Agent: валидатор, intent-правила, FAQ, fallback
agent/faq.py            FAQ-записи процессов/шагов, поиск и сборка вложений
agent/api.py            HTTP API агента: POST /process, POST /process/stream, GET /health
''',
)
patch(
    "README.md",
    '''tests/test_backend.py   Telegram-шлюз (заглушки Telegram/агента/хранилища)
''',
    '''tests/test_backend.py   Telegram-шлюз (заглушки Telegram/агента/хранилища)
tests/test_router.py    валидатор, intent-правила, FAQ, fallback, API роутера
''',
)

patch(
    "README.md",
    '''## Уточнение темы, блоки ответа и стриминг
''',
    '''## Быстрые ответы FAQ перед RAG Agent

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

FAQ хранится в `faq_entries` (`id`, `question`, `answer`, `level` = `process|step`, `process_id`,
`step_id`, `embedding`, `is_active`). Документация не дублируется:

- `process`: ответ собирается из описания процесса и его шагов; вложение — исходный `.docx` из `processes`
  (если файла нет — ответ отправляется без файла);
- `step`: ответ из названия и краткого описания шага; изображения берутся из `images` по `step_id`
  в порядке `order_number`, отсутствующие файлы пропускаются; документ процесса к шагу не прикладывается.

Управление FAQ (миграция `003_faq.sql` применяется `init-db` / `index`):

```bat
rem добавить вопрос о процессе/шаге (готовый ответ соберётся из документации)
.venv\\Scripts\\python main.py faq-add "Как оформить производство без заказа?" --process-id 4
.venv\\Scripts\\python main.py faq-add "Как заполнить пятый шаг?" --process-id 4 --step-id 42
rem свой текст ответа
.venv\\Scripts\\python main.py faq-add "Вопрос" --process-id 4 --answer "Готовый ответ"
rem изменить вопрос (embedding пересчитается) или только ответ (без пересчёта)
.venv\\Scripts\\python main.py faq-update 1 --question "Новый вопрос"
.venv\\Scripts\\python main.py faq-update 1 --answer "Новый ответ"
rem отключить/включить запись
.venv\\Scripts\\python main.py faq-update 1 --inactive
.venv\\Scripts\\python main.py faq-update 1 --active
rem список, проверка поиска, пересборка ответов после изменения документации
.venv\\Scripts\\python main.py faq-list
.venv\\Scripts\\python main.py faq-list --query "Как оформить производство?"
.venv\\Scripts\\python main.py faq-rebuild --id 1
```

Порог `FAQ_MIN_SIMILARITY` и отступ неоднозначности `FAQ_AMBIGUITY_MARGIN` настраиваются в `.env`
по результатам тестирования на реальных вопросах. Для каждого запроса фиксируются `request_id`,
причина (`invalid`, `direct_response`, `direct_agent`, `faq`, `agent_fallback`), результат валидации,
`faq_id`, similarity, факт вызова Agent и время этапов: запись `routing` сохраняется в
`request_log` (видно в трассировке админ-панели) и дублируется в лог `Route request_id=...`.

## Уточнение темы, блоки ответа и стриминг
''',
)

print("DONE")
