# NEXUS · Админ-панель RAG-бота (Консультант Пластика Окон)

Frontend админ-панели для RAG-бота по документации 1С:ERP. Четыре страницы — **Обзор**, **Пользователи**, **Трассировка**, **Подключение** — в тёмной теме по макетам Figma.

Приложение работает в двух режимах:

- **mock** (по умолчанию) — встроенный Mock API с реалистичными данными в памяти; Backend не нужен;
- **real** — запросы уходят на настоящий Backend (`/api/admin/*`), адрес и API Key задаются в разделе «Подключение».

Стек: Vite + React 18 + TypeScript + react-router-dom. Дополнительных библиотек нет: график — свой SVG, иконки — inline SVG.

## Структура

```
Admin_panel/
├── public/config.js              runtime-конфиг (в Docker генерируется из env)
├── src/
│   ├── api/
│   │   ├── http.ts               HTTP-транспорт, ApiError, сборка URL, заголовок X-API-Key
│   │   ├── client.ts             единый apiClient: mock или real транспорт
│   │   ├── mock/mockData.ts      данные Mock API (86 пользователей, 28 трасс, графики)
│   │   ├── mock/mockTransport.ts реализация всех /api/admin/* маршрутов в памяти
│   │   └── services/             dashboardService, usersService, tracesService, connectionService
│   ├── components/
│   │   ├── layout/               Sidebar, AppLayout, PageHeader
│   │   ├── ui/                   Button, Badge, Modal, ConfirmModal, Toast, Pagination, Avatar, Icon, StateViews
│   │   └── charts/ActivityChart.tsx  SVG-график активности запросов
│   ├── config/env.ts             runtime-конфиг: window.__ADMIN_CONFIG__ → VITE_* → дефолты
│   ├── config/connectionSettings.ts  параметры подключения в localStorage
│   ├── hooks/                    useAsync (loading/success/error + отмена), useDebouncedValue
│   ├── pages/                    OverviewPage, UsersPage, TracesPage, ConnectionPage
│   ├── types/api.ts              TypeScript-типы всех API-контрактов
│   ├── utils/format.ts           форматирование чисел, дат, длительностей, статусов
│   └── styles/index.css          токены темы, компоненты, адаптивность
├── Dockerfile, nginx.conf, docker-entrypoint.sh, docker-compose.yml, .env.example
└── README.md
```

Три уровня работы с данными: **UI (pages/components) → API services → транспорт** (Mock API или HTTP). Страницы не знают, откуда пришли данные.

## API-контракты

| Метод | Путь | Назначение |
|---|---|---|
| GET | `/api/admin/dashboard/summary?period=today\|7d\|30d` | Карточки «Обзора» |
| GET | `/api/admin/dashboard/activity?period=...` | Точки графика активности |
| GET | `/api/admin/dashboard/costs` | Расходы на LLM и токены |
| GET | `/api/admin/dashboard/monitoring` | Сервисы, CPU/RAM, очередь, топ пользователей |
| GET | `/api/admin/users?search=&status=&page=&pageSize=` | Список пользователей (поиск, фильтр, пагинация) |
| POST | `/api/admin/users` | Добавить пользователя (`telegramId`, `name?`, `username?`) |
| PATCH | `/api/admin/users/{id}/status` | Заблокировать/разблокировать (`{status: "active"\|"blocked"}`) |
| GET | `/api/admin/users/{id}/requests` | История запросов пользователя |
| GET | `/api/admin/traces?search=&status=&page=&pageSize=` | Список трассировок |
| GET | `/api/admin/traces/{request_id}` | Детали трассировки: цепочка обработки, Opik Trace ID, токены |
| GET | `/api/admin/traces/{request_id}/opik` | Ссылка на трассировку в Opik |
| GET | `/api/admin/health` | Проверка подключения к Backend |
| GET | `/api/admin/health/services` | Состояния сервисов (Backend, RAG Agent, Database, Opik) |

Типы ответов — в `src/types/api.ts`. Детали трассировки содержат 7 шагов цепочки: Telegram update, Backend, Queue, RAG Agent, Database, LLM, Telegram.

## Запуск локально (режим mock)

Нужен Node.js 22+.

```bash
npm install
npm run dev
```

Откройте http://localhost:5173 — приложение сразу работает на Mock API.

Сборка и предпросмотр production-сборки:

```bash
npm run build
npm run preview
```

## Конфигурация

Источники конфигурации по приоритету:

1. `window.__ADMIN_CONFIG__` из `/config.js` (в Docker генерируется entrypoint'ом из env);
2. переменные `VITE_*` (`.env.local` для `npm run dev`, см. `.env.example`);
3. значения по умолчанию: `apiMode=mock`, `apiUrl=http://host.docker.internal`, `apiPort=8000`.

| Переменная (Docker) | Vite (dev) | По умолчанию | Описание |
|---|---|---|---|
| `ADMIN_API_MODE` | `VITE_API_MODE` | `mock` | `mock` или `real` |
| `ADMIN_API_URL` | `VITE_API_URL` | `http://host.docker.internal` | Адрес Backend по умолчанию |
| `ADMIN_API_PORT` | `VITE_API_PORT` | `8000` | Порт Backend по умолчанию |
| `ADMIN_MOCK_DELAY_MS` | `VITE_MOCK_DELAY_MS` | `450` | Задержка ответов Mock API, мс |
| `ADMIN_MOCK_FORCE_ERROR` | `VITE_MOCK_FORCE_ERROR` | `false` | Mock API всегда возвращает ошибку (проверка error-состояний) |
| `ADMIN_PORT` | — | `8081` | Порт админ-панели на loopback хоста (Docker) |

Переключение mock/real происходит на этапе сборки/запуска, но пользователь в разделе «Подключение» может сменить адрес и порт Backend в любой момент — они сохраняются в `localStorage` браузера.

## Подключение и безопасность

- В разделе «Подключение» указываются **API URL**, **Порт** и **API Key**. Адрес Backend в коде не зашит.
- API Key передаётся только в заголовке `X-API-Key`, не логируется, не попадает в исходники, образ или репозиторий.
- Параметры подключения (включая ключ) хранятся **только в браузере** пользователя (`localStorage`, ключ `consultant_admin_connection_v1`).
- При включённом «Автоподключении» панель при открытии сама проверяет сохранённые параметры (`GET /api/admin/health`).
- Примеры адреса для локального запуска: `http://host.docker.internal:8000` (из Docker) или `http://localhost:8000`. Для удалённого сервера используйте HTTPS или VPN.
- Не публикуйте административный API в открытом интернете без авторизации. В Docker порт панели проброшен только на `127.0.0.1`.
- Для режима `real` Backend должен принимать запросы с origin админ-панели (CORS) и проверять `X-API-Key`.

## Docker

```bash
cp .env.example .env    # при необходимости поправьте ADMIN_API_MODE и адрес
docker compose up -d --build
```

Панель: http://localhost:8081 (порт задаётся `ADMIN_PORT`).

- Многостадийная сборка: `node:22-alpine` собирает статику, `nginx:1.27-alpine` её раздаёт.
- `docker-entrypoint.sh` при старте контейнера генерирует `/usr/share/nginx/html/config.js` из переменных окружения — пересборка при смене адреса Backend не нужна (достаточно перезапуска).
- SPA-маршруты (`/users`, `/traces`, `/connection`) отдаются через `try_files ... /index.html`.
- Секретов в образе и в `.env` нет: API Key вводится в браузере.

## Проверка сценариев

- **Обзор**: переключение периода «Сегодня / 7 дней / 30 дней» меняет карточки и график; наведение на график показывает значение точки.
- **Пользователи**: поиск (с задержкой 350 мс), фильтр по статусу, пагинация по 7 записей, «+ Добавить пользователя» (валидация Telegram ID — 5–15 цифр, дубль → ошибка 409), меню строки ⋯ → «История запросов» и «Заблокировать/Разблокировать» с подтверждением.
- **Трассировка**: поиск и фильтр статуса, выбор запроса слева (выбранный сохраняется в URL `?request=...`), цепочка обработки с длительностями, ошибка LLM показывается в шаге, кнопки «Открыть Opik».
- **Подключение**: валидация URL и порта, «Проверить подключение» (health + состояния сервисов), «Последняя проверка», переключатель автоподключения.
- **Состояния**: на всех страницах есть skeleton-загрузка, пустые состояния и ошибки с кнопкой «Повторить». Для проверки ошибок Mock API: `ADMIN_MOCK_FORCE_ERROR=true` (или `VITE_MOCK_FORCE_ERROR=true`).
- **Уведомления**: успешные действия и ошибки показываются toast-сообщениями.

## Известные ограничения

- Mock API хранит изменения в памяти: добавленные пользователи и смена статусов живут до перезагрузки страницы.
- В режиме `real` готового `/api/admin/*` на стороне Backend пока нет — контракты зафиксированы в этом README и `src/types/api.ts`; до его реализации используйте `mock`.
- Данные на страницах не обновляются автоматически (polling/WebSocket не реализованы) — обновление по кнопке «Повторить»/перезагрузке.
