import { appConfig } from '../config/env';
import { loadConnectionState } from '../config/connectionSettings';
import { createHttpTransport, type RequestConfig, type Transport } from './http';
import { createMockTransport } from './mock/mockTransport';

/**
 * Единый API-клиент. В режиме mock запросы уходят в Mock API (in-memory),
 * в режиме real — на настоящий Backend (адрес и ключ берутся из настроек подключения).
 */
function createTransport(): Transport {
  if (appConfig.apiMode === 'real') {
    return createHttpTransport(() => loadConnectionState().settings);
  }
  return createMockTransport({
    delayMs: appConfig.mockDelayMs,
    forceError: appConfig.mockForceError,
  });
}

const transport: Transport = createTransport();

export const apiClient = {
  request<T>(config: RequestConfig): Promise<T> {
    return transport<T>(config);
  },
  get<T>(
    path: string,
    query?: RequestConfig['query'],
    options?: { signal?: AbortSignal },
  ): Promise<T> {
    return transport<T>({ method: 'GET', path, query, signal: options?.signal });
  },
  post<T>(path: string, body?: unknown, options?: { signal?: AbortSignal }): Promise<T> {
    return transport<T>({ method: 'POST', path, body, signal: options?.signal });
  },
  patch<T>(path: string, body?: unknown, options?: { signal?: AbortSignal }): Promise<T> {
    return transport<T>({ method: 'PATCH', path, body, signal: options?.signal });
  },
};

export const isMockMode = appConfig.apiMode === 'mock';
