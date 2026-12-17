import type {
  ActivityPoint,
  AdminUser,
  DashboardActivity,
  DashboardCosts,
  DashboardMonitoring,
  DashboardPeriod,
  DashboardSummary,
  RequestStatus,
  TraceDetails,
  TraceStep,
  TraceSummary,
  UserRequestItem,
} from '../../types/api';

/**
 * Реалистичные тестовые данные Mock API.
 * Всё генерируется детерминированно относительно текущего момента (NOW),
 * поэтому относительные подписи «2 мин назад» и даты выглядят живыми.
 */

const NOW = new Date();

function minutesAgo(minutes: number): string {
  return new Date(NOW.getTime() - minutes * 60_000).toISOString();
}

function hoursAgo(hours: number): string {
  return minutesAgo(hours * 60);
}

function daysAgo(days: number): string {
  return hoursAgo(days * 24);
}

/** Простой детерминированный генератор 0..1 по номеру. */
function rand(seed: number): number {
  const x = Math.sin(seed * 12.9898 + 78.233) * 43758.5453;
  return x - Math.floor(x);
}

// ---------- Пользователи ----------

const TRANSLIT: Record<string, string> = {
  а: 'a', б: 'b', в: 'v', г: 'g', д: 'd', е: 'e', ё: 'e', ж: 'zh', з: 'z', и: 'i',
  й: 'y', к: 'k', л: 'l', м: 'm', н: 'n', о: 'o', п: 'p', р: 'r', с: 's', т: 't',
  у: 'u', ф: 'f', х: 'h', ц: 'ts', ч: 'ch', ш: 'sh', щ: 'sch', ъ: '', ы: 'y', ь: '',
  э: 'e', ю: 'yu', я: 'ya',
};

function toUsername(name: string): string {
  const [first = '', last = ''] = name.toLowerCase().split(' ');
  const latin = (text: string) =>
    [...text].map((ch) => TRANSLIT[ch] ?? ch).join('');
  return `${latin(first)}_${latin(last).slice(0, 1)}`;
}

const FIRST_NAMES = [
  'Ольга', 'Павел', 'Наталья', 'Михаил', 'Татьяна', 'Андрей', 'Юлия', 'Роман',
  'Светлана', 'Виктор', 'Елена', 'Кирилл', 'Ирина', 'Максим', 'Людмила', 'Артём',
  'Оксана', 'Владимир', 'Полина', 'Григорий', 'Марина', 'Николай', 'Вера', 'Денис',
  'Галина', 'Антон', 'Кристина', 'Пётр', 'Алиса', 'Егор',
];

const LAST_NAMES = [
  'Соколова', 'Морозов', 'Лебедева', 'Козлов', 'Новикова', 'Попов', 'Васильева',
  'Зайцев', 'Павлова', 'Семёнов', 'Голубева', 'Виноградов', 'Богданова', 'Воробьёв',
  'Фёдорова', 'Михайлов', 'Беляева', 'Тарасов', 'Комарова', 'Орлов', 'Киселёва',
  'Медведев', 'Ершова', 'Никитин', 'Соловьёва', 'Титов', 'Дмитриева', 'Крылов',
  'Громова', 'Ефимов',
];

function buildUsers(): AdminUser[] {
  const base: Array<Partial<AdminUser> & Pick<AdminUser, 'telegramId' | 'name' | 'username' | 'status' | 'requestsCount' | 'addedAt' | 'lastActivityAt'>> = [
    { telegramId: '482910334', name: 'Алексей Смирнов', username: 'alex_s', status: 'active', requestsCount: 124, addedAt: daysAgo(5), lastActivityAt: minutesAgo(2) },
    { telegramId: '582104992', name: 'Иван Петров', username: 'ivan_p', status: 'active', requestsCount: 98, addedAt: daysAgo(7), lastActivityAt: minutesAgo(18) },
    { telegramId: '713002184', name: 'Мария Кузнецова', username: 'maria_k', status: 'active', requestsCount: 76, addedAt: daysAgo(8), lastActivityAt: hoursAgo(1) },
    { telegramId: '610882341', name: 'Дмитрий Волков', username: 'dvolkov', status: 'blocked', requestsCount: 51, addedAt: daysAgo(9), lastActivityAt: daysAgo(1) },
    { telegramId: '912440183', name: 'Екатерина Орлова', username: 'kat_orlova', status: 'active', requestsCount: 43, addedAt: daysAgo(12), lastActivityAt: daysAgo(1) },
    { telegramId: '402113880', name: 'Сергей Иванов', username: 'serg_i', status: 'active', requestsCount: 28, addedAt: daysAgo(16), lastActivityAt: daysAgo(3) },
    { telegramId: '771200941', name: 'Анна Белова', username: 'anna_b', status: 'active', requestsCount: 19, addedAt: daysAgo(19), lastActivityAt: daysAgo(5) },
  ];

  const users: AdminUser[] = base.map((item, index) => ({
    id: `u_${index + 1}`,
    telegramId: item.telegramId,
    name: item.name,
    username: item.username,
    status: item.status,
    requestsCount: item.requestsCount,
    addedAt: item.addedAt,
    lastActivityAt: item.lastActivityAt,
  }));

  const total = 86;
  for (let i = users.length; i < total; i += 1) {
    const first = FIRST_NAMES[(i * 7) % FIRST_NAMES.length];
    const last = LAST_NAMES[(i * 11 + 3) % LAST_NAMES.length];
    const name = `${first} ${last}`;
    const status = i % 9 === 4 ? 'blocked' : 'active';
    const requestsCount = Math.max(0, 18 - Math.floor((i - 7) * 0.45) - (i % 4));
    const activityDays = 6 + (i - 7) * 0.6 + rand(i) * 2;
    users.push({
      id: `u_${i + 1}`,
      telegramId: String(100000000 + i * 137 + Math.floor(rand(i * 3) * 90)),
      name,
      username: toUsername(name),
      status,
      requestsCount,
      addedAt: daysAgo(activityDays + 5 + rand(i * 5) * 30),
      lastActivityAt: i % 13 === 0 ? null : daysAgo(activityDays),
    });
  }
  return users;
}

export const mockUsers: AdminUser[] = buildUsers();

// ---------- Dashboard ----------

interface SummarySeed {
  totalRequests: number;
  uniqueUsers: number;
  avgResponseTimeSec: number;
  notFoundCount: number;
  technicalErrors: number;
  totalChange: string;
  avgChange: string;
}

const SUMMARY_SEEDS: Record<DashboardPeriod, SummarySeed> = {
  today: {
    totalRequests: 1284,
    uniqueUsers: 86,
    avgResponseTimeSec: 3.4,
    notFoundCount: 92,
    technicalErrors: 12,
    totalChange: '+12,8% к прошлому периоду',
    avgChange: '-0,6 сек к прошлому периоду',
  },
  '7d': {
    totalRequests: 7480,
    uniqueUsers: 64,
    avgResponseTimeSec: 3.6,
    notFoundCount: 591,
    technicalErrors: 38,
    totalChange: '+5,4% к прошлому периоду',
    avgChange: '+0,2 сек к прошлому периоду',
  },
  '30d': {
    totalRequests: 31842,
    uniqueUsers: 112,
    avgResponseTimeSec: 3.5,
    notFoundCount: 2579,
    technicalErrors: 121,
    totalChange: '+18,3% к прошлому периоду',
    avgChange: '-0,4 сек к прошлому периоду',
  },
};

export function buildSummary(period: DashboardPeriod): DashboardSummary {
  const seed = SUMMARY_SEEDS[period];
  const successRequests = seed.totalRequests - seed.notFoundCount - seed.technicalErrors;
  return {
    period,
    totalRequests: seed.totalRequests,
    uniqueUsers: seed.uniqueUsers,
    avgResponseTimeSec: seed.avgResponseTimeSec,
    notFoundPercent: Math.round((seed.notFoundCount / seed.totalRequests) * 1000) / 10,
    notFoundCount: seed.notFoundCount,
    successRequests,
    technicalErrors: seed.technicalErrors,
    changes: {
      totalRequests: seed.totalChange,
      avgResponseTime: seed.avgChange,
    },
  };
}

const DAY_SHAPES: Record<DashboardPeriod, number[]> = {
  today: [
    15, 35, 55, 95, 40, 28, 65, 105, 115, 80, 75, 170, 150, 65, 30, 58, 150, 130,
    100, 120, 105, 165, 195, 205,
  ],
  '7d': [860, 1040, 1180, 980, 1120, 760, 640],
  '30d': [
    1980, 2140, 1870, 2260, 2410, 2050, 1930, 2340, 2250, 2460, 2100, 2290, 2540,
    2380, 2260,
  ],
};

const WEEKDAYS = ['Вс', 'Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб'];

function scaleToTotal(values: number[], total: number): number[] {
  const sum = values.reduce((acc, v) => acc + v, 0) || 1;
  const scaled = values.map((v) => Math.round((v / sum) * total));
  const diff = total - scaled.reduce((acc, v) => acc + v, 0);
  scaled[scaled.length - 1] += diff;
  return scaled;
}

function pad(value: number): string {
  return String(value).padStart(2, '0');
}

export function buildActivity(period: DashboardPeriod): DashboardActivity {
  const total = SUMMARY_SEEDS[period].totalRequests;
  const values = scaleToTotal(DAY_SHAPES[period], total);
  let points: ActivityPoint[];

  if (period === 'today') {
    const today = new Date(NOW);
    today.setHours(0, 0, 0, 0);
    points = values.map((value, hour) => ({ label: `${pad(hour)}:00`, value }));
  } else if (period === '7d') {
    points = values.map((value, index) => {
      const date = new Date(NOW.getTime() - (6 - index) * 86_400_000);
      return { label: WEEKDAYS[date.getDay()], value };
    });
  } else {
    points = values.map((value, index) => {
      const date = new Date(NOW.getTime() - (values.length - 1 - index) * 2 * 86_400_000);
      return { label: `${pad(date.getDate())}.${pad(date.getMonth() + 1)}`, value };
    });
  }
  return { period, total, points };
}

export const mockCosts: DashboardCosts = {
  periodLabel: 'За последние 30 дней',
  totalCostUsd: 18.42,
  inputTokens: 2_840_000,
  outputTokens: 486_000,
  avgCostPerRequestUsd: 0.014,
};

export const mockMonitoring: DashboardMonitoring = {
  cpu: { percent: 34, used: 2.1, total: 6, unit: 'vCPU' },
  ram: { percent: 62, used: 5.0, total: 8, unit: 'GB' },
  services: [
    { key: 'backend', name: 'Backend', status: 'online', latencyMs: 12 },
    { key: 'rag_agent', name: 'RAG Agent', status: 'online', latencyMs: 28 },
    { key: 'database', name: 'Database', status: 'online', latencyMs: 4 },
    { key: 'opik', name: 'Opik', status: 'online', latencyMs: 96 },
  ],
  queue: { size: 3, activeTasks: 1, avgWaitSec: 0.8 },
  topUsers: mockUsers.slice(0, 4).map((user) => ({
    id: user.id,
    name: user.name,
    username: user.username,
    requests: user.requestsCount,
  })),
};

// ---------- Трассировки ----------

const STEP_TITLES: Record<string, string> = {
  telegram_update: 'Telegram update',
  backend: 'Backend',
  queue: 'Queue',
  rag_agent: 'RAG Agent',
  database: 'Database',
  llm: 'LLM',
  telegram_send: 'Telegram',
};

interface TraceSeed {
  requestId: string;
  message: string;
  status: RequestStatus;
  minutesAgo: number;
  durationSec: number;
  userName: string;
  tokensIn: number;
  tokensOut: number;
}

const BASE_TRACES: TraceSeed[] = [
  { requestId: 'req_8f31a2', message: 'Как оформить заказ в 1С?', status: 'success', minutesAgo: 58, durationSec: 3.42, userName: 'Алексей Смирнов', tokensIn: 1240, tokensOut: 386 },
  { requestId: 'req_8f31a1', message: 'Где изменить статус?', status: 'success', minutesAgo: 61, durationSec: 2.84, userName: 'Иван Петров', tokensIn: 980, tokensOut: 274 },
  { requestId: 'req_8f319c', message: 'Не открывается форма', status: 'error', minutesAgo: 65, durationSec: 31.2, userName: 'Мария Кузнецова', tokensIn: 1120, tokensOut: 0 },
  { requestId: 'req_8f318f', message: 'Как добавить клиента?', status: 'success', minutesAgo: 69, durationSec: 3.06, userName: 'Дмитрий Волков', tokensIn: 1310, tokensOut: 402 },
  { requestId: 'req_8f3181', message: 'Найди инструкцию по производству без заказа', status: 'not_found', minutesAgo: 72, durationSec: 2.18, userName: 'Екатерина Орлова', tokensIn: 760, tokensOut: 210 },
  { requestId: 'req_8f3170', message: 'Как распечатать отчет?', status: 'success', minutesAgo: 74, durationSec: 3.31, userName: 'Сергей Иванов', tokensIn: 1180, tokensOut: 344 },
  { requestId: 'req_8f3162', message: 'Покажи шаги создания заказа поставщику', status: 'success', minutesAgo: 78, durationSec: 4.12, userName: 'Анна Белова', tokensIn: 1520, tokensOut: 468 },
];

const EXTRA_MESSAGES = [
  'Как списать материалы в производство?',
  'Как оформить перемещение товара на склад?',
  'Где посмотреть остатки на складе?',
  'Как создать заказ поставщику?',
  'Как провести инвентаризацию?',
  'Как закрыть месяц?',
  'Как заполнить шапку документа?',
  'Как добавить продукцию в документ?',
  'Как настроить права доступа?',
  'Как передать ТМЦ в эксплуатацию?',
  'Как сформировать отчет по продажам?',
  'Как изменить цену в заказе?',
  'Что такое ERP?',
  'Как вернуть товар поставщику?',
];

function hexId(seed: number): string {
  const value = Math.floor(rand(seed) * 0xfffffff).toString(16).padStart(7, '0');
  return `req_${value}`;
}

function buildTraceSeeds(): TraceSeed[] {
  const seeds: TraceSeed[] = [...BASE_TRACES];
  for (let i = 0; i < 21; i += 1) {
    const r = rand(i * 17 + 5);
    const status: RequestStatus = r < 0.72 ? 'success' : r < 0.9 ? 'not_found' : 'error';
    const user = mockUsers[(i + 5) % mockUsers.length];
    seeds.push({
      requestId: hexId(i + 1),
      message: EXTRA_MESSAGES[i % EXTRA_MESSAGES.length],
      status,
      minutesAgo: 84 + i * 17 + Math.floor(rand(i + 40) * 9),
      durationSec: status === 'error' ? 30.0 + rand(i) * 3 : 2.4 + rand(i * 2) * 2.4,
      userName: user.name,
      tokensIn: 800 + Math.floor(rand(i * 11) * 900),
      tokensOut: status === 'error' ? 0 : 200 + Math.floor(rand(i * 13) * 300),
    });
  }
  return seeds;
}

export const mockTraceSeeds: TraceSeed[] = buildTraceSeeds();

export function buildTraceSummary(seed: TraceSeed): TraceSummary {
  return {
    requestId: seed.requestId,
    message: seed.message,
    status: seed.status,
    createdAt: minutesAgo(seed.minutesAgo),
    durationSec: seed.durationSec,
    userName: seed.userName,
  };
}

function buildSteps(seed: TraceSeed): TraceStep[] {
  const factor = seed.durationSec / 3.42;
  const isError = seed.status === 'error';
  const isNotFound = seed.status === 'not_found';
  const steps: TraceStep[] = [
    {
      key: 'telegram_update',
      title: STEP_TITLES.telegram_update,
      subtitle: 'Сообщение получено',
      durationSec: 0.04,
      status: 'success',
    },
    {
      key: 'backend',
      title: STEP_TITLES.backend,
      subtitle: 'Проверка доступа · request_id создан',
      durationSec: 0.02,
      status: 'success',
    },
    {
      key: 'queue',
      title: STEP_TITLES.queue,
      subtitle: 'Задача добавлена и извлечена',
      durationSec: 0.01,
      status: 'success',
    },
    {
      key: 'rag_agent',
      title: STEP_TITLES.rag_agent,
      subtitle: 'SearchPlan сформирован',
      durationSec: 0.31,
      status: 'success',
    },
    {
      key: 'database',
      title: STEP_TITLES.database,
      subtitle: isNotFound ? 'Ничего не найдено (0 фрагментов)' : 'Найдено 4 релевантных фрагмента',
      durationSec: isNotFound ? 0.12 : 0.18,
      status: isNotFound ? 'skipped' : 'success',
    },
    {
      key: 'llm',
      title: STEP_TITLES.llm,
      subtitle: isError
        ? 'Ошибка: LLM не ответила вовремя'
        : `Сформирован ответ · ${formatTokens(seed.tokensIn)} токенов`,
      durationSec: isError ? 30.0 : 2.61 * factor,
      status: isError ? 'error' : 'success',
      error: isError
        ? 'Таймаут LLM 30 с: DeepSeek API не ответил вовремя. Пользователю отправлено сообщение об ошибке.'
        : null,
    },
    {
      key: 'telegram_send',
      title: STEP_TITLES.telegram_send,
      subtitle: isError ? 'Отправлено сообщение об ошибке' : 'Ответ успешно отправлен',
      durationSec: 0.25,
      status: 'success',
    },
  ];

  // Масштабируем длительности так, чтобы сумма совпала с общей длительностью запроса.
  if (!isError) {
    const fixed = steps
      .filter((s) => s.key !== 'llm')
      .reduce((acc, s) => acc + (s.durationSec ?? 0), 0);
    const llm = steps.find((s) => s.key === 'llm');
    if (llm) {
      llm.durationSec = Math.max(0.05, Math.round((seed.durationSec - fixed) * 100) / 100);
    }
  }
  return steps;
}

function formatTokens(value: number): string {
  return value.toLocaleString('ru-RU').replace(/\u00a0/g, ' ');
}

function roundDuration(value: number): number {
  return Math.round(value * 100) / 100;
}

export function buildTraceDetails(seed: TraceSeed): TraceDetails {
  const user = mockUsers.find((u) => u.name === seed.userName);
  const steps = buildSteps(seed).map((step) => ({
    ...step,
    durationSec: step.durationSec === null ? null : roundDuration(step.durationSec),
  }));
  const traceId = `tr_${seed.requestId.replace('req_', '')}${Math.floor(rand(seed.minutesAgo) * 900 + 100)}`;
  return {
    ...buildTraceSummary(seed),
    userId: user?.id,
    username: user?.username,
    steps,
    opikTraceId: traceId,
    opikUrl: `https://www.comet.com/opik/projects/plastika-okon-ai/traces/${traceId}`,
    tokensIn: seed.tokensIn,
    tokensOut: seed.tokensOut,
  };
}

const USER_REQUEST_MESSAGES = [
  'Как оформить производство без заказа?',
  'А как добавить продукцию?',
  'Какие поля заполнить в шапке документа?',
  'Как списать материалы в производство?',
  'Где посмотреть остатки на складе?',
  'Как передать ТМЦ в эксплуатацию?',
  'Какая цель процесса учета ТМЦ?',
  'Как распечатать отчет?',
];

export function buildUserRequests(user: AdminUser): UserRequestItem[] {
  const count = Math.min(user.requestsCount, 12);
  const items: UserRequestItem[] = [];
  const seed = Number(user.telegramId) || 1;
  for (let i = 0; i < count; i += 1) {
    const r = rand(seed + i * 7);
    const status: RequestStatus = r < 0.78 ? 'success' : r < 0.94 ? 'not_found' : 'error';
    items.push({
      requestId: hexId(seed + i * 13),
      message: USER_REQUEST_MESSAGES[(seed + i * 3) % USER_REQUEST_MESSAGES.length],
      status,
      createdAt: minutesAgo(i * 190 + 12 + Math.floor(rand(seed + i) * 60)),
      durationSec: status === 'error' ? 30.2 : Math.round((2.4 + rand(seed + i * 5) * 1.8) * 100) / 100,
    });
  }
  return items;
}
