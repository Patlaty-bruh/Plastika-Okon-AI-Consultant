import type { ConnectionSettings } from '../config/connectionSettings';

/** Ошибка API-слоя: понятное сообщение для UI (+ HTTP-статус, если есть). */
export class ApiError extends Error {
  readonly status: number | null;

  constructor(message: string, status: number | null = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

export type HttpMethod = 'GET' | 'POST' | 'PATCH' | 'DELETE';

export interface RequestConfig {
  method: HttpMethod;
  path: string;
  query?: Record<string, string | number | undefined | null>;
  body?: unknown;
  signal?: AbortSignal;
}

/** Транспорт API: реальный HTTP к Backend админ-панели. */
export type Transport = <T>(config: RequestConfig) => Promise<T>;

/**
 * Собирает базовый URL из полей «API URL» и «Порт».
 * Если в URL уже указан порт (например https://example.com:8443) — он сохраняется.
 */
export function buildBaseUrl(apiUrl: string, port: string): string {
  const raw = apiUrl.trim();
  if (!raw || raw === 'same-origin' || raw === '/') {
    const trimmed = port.trim();
    if (trimmed && window.location.port !== trimmed) {
      return `${window.location.protocol}//${window.location.hostname}:${trimmed}`;
    }
    return window.location.origin;
  }
  let parsed: URL;
  try {
    parsed = new URL(raw);
  } catch {
    throw new ApiError('API URL должен быть корректным адресом, например http://localhost');
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new ApiError('API URL должен начинаться с http:// или https://');
  }
  const trimmedPort = port.trim();
  if (trimmedPort) {
    const portNumber = Number(trimmedPort);
    if (!Number.isInteger(portNumber) || portNumber < 1 || portNumber > 65535) {
      throw new ApiError('Порт должен быть целым числом от 1 до 65535.');
    }
    if (!parsed.port) {
      parsed.port = String(portNumber);
    }
  }
  return parsed.origin;
}

function buildQueryString(query: RequestConfig['query']): string {
  if (!query) return '';
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query)) {
    if (value === undefined || value === null || value === '') continue;
    params.set(key, String(value));
  }
  const text = params.toString();
  return text ? `?${text}` : '';
}

function statusToMessage(status: number): string {
  if (status === 401 || status === 403) {
    return 'Доступ запрещён. Проверьте API Key в разделе «Подключение».';
  }
  if (status === 503) return 'Сервис временно недоступен. Попробуйте позже.';
  if (status === 404) return 'Запрошенный ресурс не найден.';
  if (status >= 500) return `Сервер вернул ошибку ${status}. Попробуйте позже.`;
  return `Запрос отклонён сервером (HTTP ${status}).`;
}

/** Реальный HTTP-транспорт. Ключ передаётся только в заголовке и никуда не логируется. */
export function createHttpTransport(getSettings: () => ConnectionSettings): Transport {
  return async function httpTransport<T>(config: RequestConfig): Promise<T> {
    const settings = getSettings();
    const baseUrl = buildBaseUrl(settings.apiUrl, settings.port);
    const url = `${baseUrl}${config.path}${buildQueryString(config.query)}`;

    const headers: Record<string, string> = { Accept: 'application/json' };
    if (config.body !== undefined) headers['Content-Type'] = 'application/json';

    let response: Response;
    try {
      response = await fetch(url, {
        method: config.method,
        headers,
        body: config.body !== undefined ? JSON.stringify(config.body) : undefined,
        signal: config.signal,
      });
    } catch (error) {
      if (error instanceof DOMException && error.name === 'AbortError') throw error;
      throw new ApiError(
        'Не удалось подключиться к серверу. Проверьте адрес и доступность Backend.',
      );
    }

    if (!response.ok) {
      let detail = '';
      try {
        const payload = (await response.json()) as { detail?: unknown };
        if (typeof payload?.detail === 'string') detail = payload.detail;
      } catch {
        // тело не JSON — используем стандартное сообщение по статусу
      }
      throw new ApiError(detail || statusToMessage(response.status), response.status);
    }

    if (response.status === 204) return undefined as T;
    try {
      return (await response.json()) as T;
    } catch {
      throw new ApiError('Сервер вернул некорректный ответ (не JSON).', response.status);
    }
  };
}
