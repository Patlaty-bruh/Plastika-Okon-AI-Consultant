/**
 * Типы данных админ-панели: сущности и контракты будущего Backend API.
 * Все даты — ISO-строки; время в секундах — number.
 */

/** Период статистики на странице «Обзор». */
export type DashboardPeriod = 'today' | '7d' | '30d';

export type RequestStatus = 'success' | 'not_found' | 'error';

// ---------- Dashboard ----------

export interface DashboardSummary {
  period: DashboardPeriod;
  totalRequests: number;
  uniqueUsers: number;
  avgResponseTimeSec: number;
  notFoundPercent: number;
  notFoundCount: number;
  successRequests: number;
  technicalErrors: number;
  /** Изменения относительно предыдущего периода (текст для карточек). */
  changes: {
    totalRequests: string;
    avgResponseTime: string;
  };
}

export interface ActivityPoint {
  label: string;
  value: number;
}

export interface DashboardActivity {
  period: DashboardPeriod;
  total: number;
  points: ActivityPoint[];
}

export interface DashboardCosts {
  periodLabel: string;
  totalCostUsd: number | null;
  inputTokens: number;
  outputTokens: number;
  avgCostPerRequestUsd: number | null;
}

export type ServiceKey = 'backend' | 'rag_agent' | 'database' | 'opik';
export type ServiceState = 'online' | 'offline' | 'degraded';

export interface ServiceStatus {
  key: ServiceKey;
  name: string;
  status: ServiceState;
  latencyMs?: number;
}

export interface ResourceUsage {
  percent: number;
  used: number;
  total: number;
  unit: string;
}

export interface QueueStats {
  size: number;
  activeTasks: number;
  avgWaitSec: number;
}

export interface ActiveUser {
  id: string;
  name: string;
  username: string;
  requests: number;
}

export interface DashboardMonitoring {
  cpu: ResourceUsage | null;
  ram: ResourceUsage | null;
  services: ServiceStatus[];
  queue: QueueStats;
  topUsers: ActiveUser[];
}

// ---------- Users ----------

export type UserStatus = 'active' | 'blocked';

export interface AdminUser {
  id: string;
  telegramId: string;
  name: string;
  username: string;
  status: UserStatus;
  requestsCount: number;
  addedAt: string;
  lastActivityAt: string | null;
}

export interface UsersListQuery {
  search?: string;
  status?: UserStatus | 'all';
  page?: number;
  pageSize?: number;
}

export interface UsersListResponse {
  items: AdminUser[];
  total: number;
  page: number;
  pageSize: number;
}

export interface AddUserPayload {
  telegramId: string;
  name?: string;
  username?: string;
}

export interface UpdateUserPayload {
  name: string;
  username: string;
}

export interface UpdateUserStatusPayload {
  status: UserStatus;
}

export interface UserRequestItem {
  requestId: string;
  message: string;
  status: RequestStatus;
  createdAt: string;
  durationSec: number;
}

export interface UserRequestsResponse {
  items: UserRequestItem[];
  total: number;
}

// ---------- Traces ----------

export interface TraceSummary {
  requestId: string;
  message: string;
  status: RequestStatus;
  createdAt: string;
  durationSec: number;
  userName?: string;
}

export interface TracesListQuery {
  search?: string;
  status?: RequestStatus | 'all';
  page?: number;
  pageSize?: number;
}

export interface TracesListResponse {
  items: TraceSummary[];
  total: number;
  page: number;
  pageSize: number;
}

export type TraceStepKey =
  | 'telegram_update'
  | 'backend'
  | 'queue'
  | 'rag_agent'
  | 'database'
  | 'llm'
  | 'telegram_send';

export type TraceStepStatus = 'success' | 'error' | 'skipped';

export interface TraceStep {
  key: TraceStepKey;
  title: string;
  subtitle: string;
  durationSec: number | null;
  status: TraceStepStatus;
  error?: string | null;
}

export interface TraceDetails extends TraceSummary {
  userId?: string;
  username?: string;
  steps: TraceStep[];
  opikTraceId: string;
  opikUrl: string;
  tokensIn: number;
  tokensOut: number;
}

export interface TraceOpikResponse {
  requestId: string;
  traceId: string;
  url: string;
}

// ---------- Connection / Health ----------

export interface HealthResponse {
  status: 'ok' | 'degraded' | 'down';
  version?: string;
  checkedAt: string;
  latencyMs: number;
  /** Причина недоступности Backend бота (если status = down). */
  detail?: string;
}

export interface ServicesHealthResponse {
  services: ServiceStatus[];
  checkedAt: string;
}

// ---------- Ошибки ----------

export interface ErrorItem {
  requestId: string;
  component: string;
  title: string;
  message: string;
  createdAt: string;
  stageTitle?: string;
}

export interface ErrorsListQuery {
  component?: string;
  dateFrom?: string;
  dateTo?: string;
  page?: number;
  pageSize?: number;
}

export interface ErrorsListResponse {
  items: ErrorItem[];
  total: number;
  page: number;
  pageSize: number;
}
