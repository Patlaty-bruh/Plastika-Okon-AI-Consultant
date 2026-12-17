import type {
  AddUserPayload,
  AdminUser,
  DashboardPeriod,
  HealthResponse,
  RequestStatus,
  ServicesHealthResponse,
  TraceDetails,
  TraceOpikResponse,
  TraceSummary,
  UserStatus,
} from '../../types/api';
import { ApiError, type RequestConfig, type Transport } from '../http';
import {
  buildActivity,
  buildSummary,
  buildTraceDetails,
  buildTraceSummary,
  buildUserRequests,
  mockCosts,
  mockMonitoring,
  mockTraceSeeds,
  mockUsers,
} from './mockData';

export interface MockOptions {
  delayMs: number;
  forceError?: boolean;
}

const PERIODS: DashboardPeriod[] = ['today', '7d', '30d'];
const USER_STATUSES: UserStatus[] = ['active', 'blocked'];
const REQUEST_STATUSES: RequestStatus[] = ['success', 'not_found', 'error'];

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function clone<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

function parsePeriod(value: unknown): DashboardPeriod {
  return PERIODS.includes(value as DashboardPeriod) ? (value as DashboardPeriod) : 'today';
}

function asString(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

function paginate<T>(items: T[], page: number, pageSize: number) {
  const safePage = Math.max(1, page);
  const start = (safePage - 1) * pageSize;
  return {
    items: items.slice(start, start + pageSize),
    total: items.length,
    page: safePage,
    pageSize,
  };
}

/**
 * Mock API: реализует те же контракты `/api/admin/*`, что и будущий Backend.
 * Данные лежат в памяти модуля; изменения (добавление пользователя, блокировка) живут до перезагрузки страницы.
 */
export function createMockTransport(options: MockOptions): Transport {
  function handler<T>(config: RequestConfig): T {
    const method = config.method;
    const path = config.path;
    const query = config.query ?? {};
    const body = (config.body ?? {}) as Record<string, unknown>;

    // --- Connection / health ---
    if (method === 'GET' && path === '/api/admin/health') {
      const result: HealthResponse = {
        status: 'ok',
        version: 'mock-1.0',
        checkedAt: new Date().toISOString(),
        latencyMs: 18,
      };
      return result as T;
    }
    if (method === 'GET' && path === '/api/admin/health/services') {
      const result: ServicesHealthResponse = {
        services: clone(mockMonitoring.services),
        checkedAt: new Date().toISOString(),
      };
      return result as T;
    }

    // --- Dashboard ---
    if (method === 'GET' && path === '/api/admin/dashboard/summary') {
      return buildSummary(parsePeriod(query.period)) as T;
    }
    if (method === 'GET' && path === '/api/admin/dashboard/activity') {
      return buildActivity(parsePeriod(query.period)) as T;
    }
    if (method === 'GET' && path === '/api/admin/dashboard/costs') {
      return clone(mockCosts) as T;
    }
    if (method === 'GET' && path === '/api/admin/dashboard/monitoring') {
      return clone(mockMonitoring) as T;
    }

    // --- Users ---
    if (method === 'GET' && path === '/api/admin/users') {
      const search = asString(query.search).trim().toLowerCase();
      const status = asString(query.status);
      const page = Number(query.page ?? 1) || 1;
      const pageSize = Number(query.pageSize ?? 7) || 7;

      const filtered = mockUsers
        .filter((user) => {
          if (status === 'active' || status === 'blocked') {
            if (user.status !== status) return false;
          }
          if (!search) return true;
          const haystack = `${user.name} ${user.username} ${user.telegramId}`.toLowerCase();
          return haystack.includes(search);
        })
        .sort((a, b) => {
          const aTime = new Date(a.lastActivityAt ?? a.addedAt).getTime();
          const bTime = new Date(b.lastActivityAt ?? b.addedAt).getTime();
          return bTime - aTime;
        });

      return paginate(filtered, page, pageSize) as T;
    }

    if (method === 'POST' && path === '/api/admin/users') {
      const payload = body as Partial<AddUserPayload>;
      const telegramId = asString(payload.telegramId).trim();
      if (!/^\d{5,15}$/.test(telegramId)) {
        throw new ApiError('Telegram ID должен состоять из 5–15 цифр.', 422);
      }
      if (mockUsers.some((user) => user.telegramId === telegramId)) {
        throw new ApiError('Пользователь с таким Telegram ID уже существует.', 409);
      }
      const name = asString(payload.name).trim();
      const username = asString(payload.username).trim().replace(/^@/, '');
      const created: AdminUser = {
        id: `u_${Date.now()}`,
        telegramId,
        name: name || `Пользователь ${telegramId.slice(-4)}`,
        username: username || `user_${telegramId.slice(-4)}`,
        status: 'active',
        requestsCount: 0,
        addedAt: new Date().toISOString(),
        lastActivityAt: null,
      };
      mockUsers.push(created);
      return clone(created) as T;
    }

    const userStatusMatch = /^\/api\/admin\/users\/([^/]+)\/status$/.exec(path);
    if (method === 'PATCH' && userStatusMatch) {
      const userId = decodeURIComponent(userStatusMatch[1]);
      const user = mockUsers.find((item) => item.id === userId);
      if (!user) throw new ApiError('Пользователь не найден.', 404);
      const status = body.status as UserStatus;
      if (!USER_STATUSES.includes(status)) {
        throw new ApiError('Недопустимый статус пользователя.', 422);
      }
      user.status = status;
      return clone(user) as T;
    }

    const userRequestsMatch = /^\/api\/admin\/users\/([^/]+)\/requests$/.exec(path);
    if (method === 'GET' && userRequestsMatch) {
      const userId = decodeURIComponent(userRequestsMatch[1]);
      const user = mockUsers.find((item) => item.id === userId);
      if (!user) throw new ApiError('Пользователь не найден.', 404);
      const items = buildUserRequests(user);
      return { items, total: user.requestsCount } as T;
    }

    // --- Traces ---
    if (method === 'GET' && path === '/api/admin/traces') {
      const search = asString(query.search).trim().toLowerCase();
      const status = asString(query.status);
      const page = Number(query.page ?? 1) || 1;
      const pageSize = Number(query.pageSize ?? 30) || 30;

      const filtered: TraceSummary[] = mockTraceSeeds
        .map(buildTraceSummary)
        .filter((trace) => {
          if (REQUEST_STATUSES.includes(status as RequestStatus) && trace.status !== status) {
            return false;
          }
          if (!search) return true;
          return (
            trace.requestId.toLowerCase().includes(search) ||
            trace.message.toLowerCase().includes(search)
          );
        })
        .sort((a, b) => new Date(b.createdAt).getTime() - new Date(a.createdAt).getTime());

      return paginate(filtered, page, pageSize) as T;
    }

    const traceOpikMatch = /^\/api\/admin\/traces\/([^/]+)\/opik$/.exec(path);
    if (method === 'GET' && traceOpikMatch) {
      const requestId = decodeURIComponent(traceOpikMatch[1]);
      const seed = mockTraceSeeds.find((item) => item.requestId === requestId);
      if (!seed) throw new ApiError('Запрос не найден.', 404);
      const details = buildTraceDetails(seed);
      const result: TraceOpikResponse = {
        requestId,
        traceId: details.opikTraceId,
        url: details.opikUrl,
      };
      return result as T;
    }

    const traceDetailsMatch = /^\/api\/admin\/traces\/([^/]+)$/.exec(path);
    if (method === 'GET' && traceDetailsMatch) {
      const requestId = decodeURIComponent(traceDetailsMatch[1]);
      const seed = mockTraceSeeds.find((item) => item.requestId === requestId);
      if (!seed) throw new ApiError('Запрос не найден.', 404);
      const details: TraceDetails = buildTraceDetails(seed);
      return clone(details) as T;
    }

    throw new ApiError(`Mock API: маршрут ${method} ${path} не реализован.`, 404);
  }

  return async function mockTransport<T>(config: RequestConfig): Promise<T> {
    const jitter = Math.round(Math.random() * 180);
    const delay = Math.max(120, options.delayMs + jitter);
    await sleep(delay);
    if (config.signal?.aborted) {
      throw new DOMException('Aborted', 'AbortError');
    }
    if (options.forceError) {
      throw new ApiError(
        'Mock API: имитация ошибки сервера (включена настройка mockForceError / VITE_MOCK_FORCE_ERROR).',
        500,
      );
    }
    return handler<T>(config);
  };
}
