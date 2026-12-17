import type { HealthResponse, ServicesHealthResponse } from '../../types/api';
import { apiClient } from '../client';

/** Сервис раздела «Подключение»: проверка доступности Backend'а и состояний сервисов. */
export const connectionService = {
  checkHealth(signal?: AbortSignal): Promise<HealthResponse> {
    return apiClient.get<HealthResponse>('/api/admin/health', undefined, { signal });
  },

  checkServices(signal?: AbortSignal): Promise<ServicesHealthResponse> {
    return apiClient.get<ServicesHealthResponse>('/api/admin/health/services', undefined, {
      signal,
    });
  },
};
