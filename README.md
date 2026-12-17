# NEXUS · Админ-панель RAG-бота (Консультант Пластика Окон)

Админ-панель для Telegram-бота по документации 1С:ERP: **Обзор**, **Пользователи**, **Трассировка**, **Ошибки**, **Подключение**. Тёмная тема по макетам Figma.

Панель состоит из двух частей и работает с реальными данными:

- **`src/`** — frontend (Vite + React 18 + TypeScript + react-router-dom, без дополнительных библиотек: график — свой SVG, иконки — inline SVG);
- **`backend/`** — Backend админ-панели (FastAPI): проксирует запросы `/api/admin/*` в административный API Backend бота, проверяет доступность сервисов (Backend, RAG Agent, Database, Opik).

Административный API самого бота (данные в PostgreSQL: пользователи, запросы, этапы, ошибки) включён в проект бота (`backend/app/api/admin.py`, `backend/app/database/admin_store.py`, `backend/app/services/admin_service.py`). Отдельного логина/авторизации у панели нет.

## Структура

```
Admin_panel/
├── backend/                      Backend админ-панели (FastAPI)
│   ├── app/
│   │   ├── main.py               create_app(): CORS, /health, роутер /api/admin
│   │   ├── config.py             AdminSettings из .env (BOT_BACKEND_URL, BOT_BACKEND_API_KEY, ...)
│   │   ├── client.py             BotBackendClient — HTTP-клиент к административному API бота
│   │   ├── routes.py             проксирующие эндпоинты + health + health/services
│   │   └── schemas.py            Pydantic-схемы (camelCase, как во frontend)
│   ├── Dockerfile, requirements.txt
├── public/config.js              runtime-конфиг (в Docker генерируется из env)
├── src/
│   ├── api/
│   │   ├── http.ts               HTTP-транспорт, ApiError, сборка базового URL
│   │   ├── client.ts             единый apiClient (get/post/patch)
│   │   └── services/             dashboardService, usersService, tracesService, errorsService, connectionService
│   ├── components/
│   │   ├── layout/               Sidebar, AppLayout, PageHeader
│   │   ├── ui/                   Button, Badge, Modal, ConfirmModal, Toast, Pagination, Avatar, Icon, StateViews
│   │   └── charts/ActivityChart.tsx  SVG-график активности запросов
│   ├── config/env.ts             runtime-конфиг: window.__ADMIN_CONFIG__ → VITE_* → дефолты
│   ├── config/connectionSettings.ts  адрес Backend в localStorage
│   ├── hooks/                    useAsync (loading/success/error + отмена), useDebouncedValue
│   ├── pages/                    OverviewPage, UsersPage, TracesPage, ErrorsPage, ConnectionPage
│   ├── types/api.ts              TypeScript-типы всех API-контрактов
│   ├── utils/format.ts           форматирование чисел, дат, длительностей, статусов
│   └── styles/index.css          токены темы, компоненты, адаптивность
├── Dockerfile, nginx.conf, docker-entrypoint.sh, docker-compose.yml, .env.example
└── README.md
```

Три уровня: **UI (pages/components) → API services → HTTP-транспорт**. Страницы не знают адреса Backend и не формируют URL.

## Страницы

- **Обзор** — Всего запросов, Уникальные пользователи, Среднее время ответа, Не найдено информации (за период Сегодня / 7 дней / 30 дней); график активности; расходы на LLM (токены, стоимость, средняя цена запроса за 30 дней); мониторинг системы (Backend, RAG Agent, Database, Opik + CPU/RAM); очередь (размер, активные задачи, среднее ожидание, успешные запросы, технические ошибки); активные пользователи.
- **Пользователи** — поиск по Telegram ID / имени / username, фильтр по статусу, пагинация, добавление по Telegram ID, редактирование имени и username, блокировка/разблокировка с подтверждением, история запросов пользователя.
- **Трассировка** — список запросов (поиск по request_id/сообщению, фильтр статуса), детали: вопрос, пользователь, длительность, 7 шагов цепочки (Telegram update → Backend → Queue → RAG Agent → Database → LLM → Telegram) с длительностью/статусом/ошибкой, Trace ID и токены, кнопки «Открыть Opik».
- **Ошибки** — журнал технических ошибок (время, компонент, текст, request_id) с фильтрами по компоненту и датам; клик по запросу открывает трассировку.
- **Подключение** — API URL и порт Backend админ-панели, «Проверить подключение», статус, последняя проверка, автоподключение при запуске, подсказки по локальному/удалённому подключению и безопасности.

## API-контракты

Frontend и Backend админ-панели используют пути `/api/admin/*`. Backend панели проксирует их в административный API бота (по умолчанию `http://localhost:8000`). К методам бота добавляется заголовок `X-API-Key` со значением `BOT_BACKEND_API_KEY` (= `ADMIN_API_KEY` в `.env` бота); во frontend этот ключ не передаётся и не хранится.

| Метод | Путь | Назначение |
|---|---|---|
| GET | `/api/admin/dashboard/summary?period=today\|7d\|30d` | Карточки «Обзора» |
| GET | `/api/admin/dashboard/activity?period=...` | Точки графика активности |
| GET | `/api/admin/dashboard/costs` | Расходы на LLM и токены (30 дней) |
| GET | `/api/admin/dashboard/monitoring` | Сервисы, CPU/RAM, очередь, топ пользователей |
| GET | `/api/admin/users?search=&status=&page=&pageSize=` | Список пользователей |
| POST | `/api/admin/users` | Добавить пользователя (`telegramId`, `name?`, `username?`) |
| PATCH | `/api/admin/users/{id}` | Редактировать профиль (`{name, username}`) |
| PATCH | `/api/admin/users/{id}/status` | Заблокировать/разблокировать (`{status: "active"\|"blocked"}`) |
| GET | `/api/admin/users/{id}/requests` | История запросов пользователя |
| GET | `/api/admin/traces?search=&status=&page=&pageSize=` | Список трассировок |
| GET | `/api/admin/traces/{request_id}` | Детали: 7 шагов цепочки, Opik Trace ID, токены |
| GET | `/api/admin/traces/{request_id}/opik` | Ссылка на трассировку в Opik |
| GET | `/api/admin/errors?component=&dateFrom=&dateTo=&page=&pageSize=` | Журнал технических ошибок |
| GET | `/api/admin/health` | Проверка подключения к Backend бота |
| GET | `/api/admin/health/services` | Состояния сервисов (Backend, RAG Agent, Database, Opik) |

Типы ответов — в `src/types/api.ts` (и дублируются в `backend/app/schemas.py`).

## Какие данные и откуда берутся

Все данные — реальные, из PostgreSQL бота (таблицы создаются автоматически при старте backend'а бота: `telegram_users`, `request_log`, плюс существующие `telegram_chats`, `telegram_messages`):

- **пользователи** — таблица `telegram_users` (пополняется из `ALLOWED_CHAT_ID` и из сообщений; статус `active`/`blocked` учитывается Telegram-шлюзом при приёме сообщений);
- **запросы и трассировки** — таблица `request_log`: `request_id`, пользователь, сообщение, статус (`success`/`not_found`/`error`), длительность, время ожидания в очереди, этапы цепочки (JSON), токены, длительность LLM и поиска по БД, `opik_trace_id`, текст ошибки;
- **ошибки** — записи `request_log` со статусом `error` или `not_found` с ошибками на этапах (сборка в `admin_service.py`);
- **расходы на LLM** — токены из `request_log` × тарифы `LLM_PRICE_INPUT_PER_M` / `LLM_PRICE_OUTPUT_PER_M` (оценка, USD за 1 млн токенов);
- **мониторинг** — `/health` Backend бота, `/health` RAG Agent, `SELECT 1` к БД, запрос к Opik API (`OPIK_API_URL`, `OPIK_WORKSPACE`), CPU/RAM процесса контейнера backend'а (cgroup / `psutil`-подобный расчёт), очередь — фактическое состояние `asyncio.Queue` воркера;
- **активность** — распределение запросов по часам/дням в часовом поясе `ADMIN_TIMEZONE`;
- **Opik-ссылка** — `OPIK_UI_URL_TEMPLATE` с подстановкой проекта и trace_id.

RAG-агент возвращает метрики запроса (`AgentMetrics`: вызовы и время LLM, время поиска, токены, найденные фрагменты, `opik_trace_id`), которые backend бота сохраняет в `request_log`.

## Запуск через Docker (рекомендуется)

Нужен запущенный стек бота (см. корневой `README.md` проекта: `docker compose up -d` в корне — поднимает `database`, `agent`, `backend` с портом `127.0.0.1:8000`).

```bash
cd Admin_panel
cp .env.example .env
# в .env укажите BOT_BACKEND_API_KEY = ADMIN_API_KEY из .env бота
docker compose up -d --build
```

Панель: http://localhost:8081 (порт задаётся `ADMIN_PORT`).
API панели: http://localhost:8081/api/admin/* (nginx проксирует `/api/` в контейнер `admin-backend`).

- `docker compose` в `Admin_panel` поднимает два сервиса в своей сети: `admin` (nginx + статика) и `admin-backend` (FastAPI). Административный API бота доступен из контейнера по `http://host.docker.internal:8000` (переменная `BOT_BACKEND_DOCKER_URL` в `.env`, по умолчанию `http://host.docker.internal:8000`).
- Контейнер `admin-backend` обязательно должен видеть API бота: в `docker-compose.yml` прописан `extra_hosts: host.docker.internal:host-gateway`.
- `docker-entrypoint.sh` при старте контейнера `admin` генерирует `/config.js` из `ADMIN_API_URL` / `ADMIN_API_PORT` (по умолчанию пустые — панель обращается к тому же адресу, где открыта, т.е. к nginx с проксированием `/api/`).
- Секретов в образе нет: `BOT_BACKEND_API_KEY` приходит только из `.env` во время запуска контейнера `admin-backend`.

## Запуск локально (разработка)

Backend админ-панели (Python 3.13+, порт 8080):

```bash
cd Admin_panel
python -m venv .venv
.venv\Scripts\python -m pip install -r backend\requirements.txt
.venv\Scripts\python -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8080
```

Проверка: http://localhost:8080/api/admin/health → `{"status":"ok",...}`.
Frontend (Node.js 22+):

```bash
npm install
npm run dev
```

Откройте http://localhost:5173. Dev-сервер Vite проксирует `/api` на `http://localhost:8080` (см. `vite.config.ts`); при необходимости адрес API можно задать в `src/config/env.ts`/`.env.local` (`VITE_API_URL`, `VITE_API_PORT`) или на странице «Подключение».

Production-сборка frontend:

```bash
npm run build
npm run preview
```

## Конфигурация

Backend админ-панели читает `Admin_panel/.env`:

| Переменная | По умолчанию | Описание |
|---|---|---|
| `BOT_BACKEND_URL` | `http://localhost:8000` | Адрес административного API Backend бота |
| `BOT_BACKEND_API_KEY` | — | Ключ `X-API-Key` административного API бота (= `ADMIN_API_KEY` в `.env` бота) |
| `ALLOWED_ORIGINS` | `http://localhost:5173,http://localhost:8081` | Разрешённые Origin для CORS |
| `REQUEST_TIMEOUT_SECONDS` | `15` | Таймаут запросов к API бота |
| `HEALTH_TIMEOUT_SECONDS` | `10` | Таймаут проверки сервисов |
| `LOG_LEVEL` | `INFO` | Уровень логирования |
| `BOT_BACKEND_DOCKER_URL` | `http://host.docker.internal:8000` | Адрес API бота для контейнера `admin-backend` |

Frontend (runtime-конфиг, приоритет: `window.__ADMIN_CONFIG__` из `/config.js` → `VITE_*` → значения по умолчанию):

| Переменная (Docker) | Vite (dev) | По умолчанию | Описание |
|---|---|---|---|
| `ADMIN_API_URL` | `VITE_API_URL` | `http://localhost` | Адрес API админ-панели, показываемый в форме «Подключение» |
| `ADMIN_API_PORT` | `VITE_API_PORT` | `8080` | Порт API админ-панели |
| `ADMIN_PORT` | — | `8081` | Порт панели на loopback хоста (Docker) |

Переменные бота, относящиеся к админ-панели (`Консультант Пластика Окон/.env`): `ADMIN_API_KEY`, `AGENT_ADMIN_API_KEY`, `BACKEND_PORT=8000`, `ADMIN_TIMEZONE=Europe/Moscow`, `LLM_PRICE_INPUT_PER_M=0.27`, `LLM_PRICE_OUTPUT_PER_M=1.10`, `OPIK_API_URL`, `OPIK_WORKSPACE=default`, `OPIK_UI_URL_TEMPLATE`. Если `ADMIN_API_KEY` пуст, административный API бота не принимает запросы (панель покажет ошибку подключения).

## Подключение и безопасность

- В разделе «Подключение» указываются **API URL** и **Порт** Backend админ-панели. Адрес не зашит в коде: пустое поле означает «тот же адрес, что и у панели».
- Параметры подключения хранятся в браузере пользователя (`localStorage`, ключ `consultant_admin_connection_v2`).
- При включённом «Автоподключении» панель при открытии сама проверяет доступность Backend (`GET /api/admin/health`).
- Логина, регистрации и API-ключей для панели нет. Поэтому не публикуйте её в открытом интернете: в Docker порт панели проброшен только на `127.0.0.1`. Для удалённого доступа используйте HTTPS или VPN.
- Связь панели с административным API бота защищена ключом `ADMIN_API_KEY` (заголовок `X-API-Key`); ключ хранится только в `.env` (не в git) и не попадает во frontend, образы и логи.
- `ADMIN_API_KEY` и `AGENT_ADMIN_API_KEY` — разные ключи: второй закрывает внутренний `/process` RAG-агента для backend'а бота.
- Административный API бота слушает только loopback (`127.0.0.1:8000`).

## Проверка сценариев

- **Обзор**: периоды «Сегодня / 7 дней / 30 дней» меняют карточки и график; наведение на график показывает значение; кнопка «Обновить всё» перезагружает все блоки; если какой-то блок не загрузился — свой error-state с «Повторить».
- **Пользователи**: поиск (задержка 350 мс), фильтр по статусу, пагинация по 7 записей, «+ Добавить пользователя» (валидация Telegram ID — 5–15 цифр, дубль → 409), меню строки ⋯ → «Редактировать» (имя и username, Telegram ID не меняется), «История запросов» и «Заблокировать/Разблокировать» с подтверждением, toast-уведомления.
- **Трассировка**: поиск и фильтр статуса, выбор запроса слева (сохраняется в URL `?request=...`), цепочка из 7 шагов с длительностями, пропущенные/ошибочные шаги выделены, кнопки «Открыть Opik».
- **Ошибки**: фильтры по компоненту и датам, переход к трассировке по `request_id`.
- **Подключение**: валидация URL и порта, «Проверить подключение» (health + состояния сервисов), «Последняя проверка», переключатель автоподключения.
- **Состояния**: на всех страницах есть skeleton-загрузка, пустые состояния и ошибки с кнопкой «Повторить». Чтобы проверить error-state, укажите в «Подключении» неверный порт или остановите backend.

## Известные ограничения

- Данные на страницах не обновляются автоматически (нет polling/WebSocket) — обновление по кнопке «Повторить»/перезагрузке страницы.
- Метрики CPU/RAM — процесса контейнера `admin-backend` (не всего хоста), поэтому значения зависят от запуска.
- Стоимость запросов — оценка по тарифам из `.env`, а не фактические счета DeepSeek.
- Технические ошибки без записи в `request_log` (например, падение backend'а бота) в журнал «Ошибки» не попадают.
- История запросов ограничена записями `request_log`, которые начали собираться после включения административного API.
