import { loadConnectionState } from '../config/connectionSettings';
import { createHttpTransport, type RequestConfig, type Transport } from './http';

/**
 * Единый API-клиент. Запросы уходят на Backend админ-панели (FastAPI),
 * адрес и API Key берутся из настроек подключения (раздел «Подключение»).
 */
const transport: Transport = createHttpTransport(() => loadConnectionState().settings);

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
