import type {
  TraceDetails,
  TraceOpikResponse,
  TracesListQuery,
  TracesListResponse,
} from '../../types/api';
import { apiClient } from '../client';

/** Сервис страницы «Трассировка»: список запросов, детали, ссылка на Opik. */
export const tracesService = {
  list(params: TracesListQuery, signal?: AbortSignal): Promise<TracesListResponse> {
    return apiClient.get<TracesListResponse>(
      '/api/admin/traces',
      {
        search: params.search?.trim() || undefined,
        status: params.status && params.status !== 'all' ? params.status : undefined,
        page: params.page ?? 1,
        pageSize: params.pageSize ?? 30,
      },
      { signal },
    );
  },

  get(requestId: string, signal?: AbortSignal): Promise<TraceDetails> {
    return apiClient.get<TraceDetails>(
      `/api/admin/traces/${encodeURIComponent(requestId)}`,
      undefined,
      { signal },
    );
  },

  getOpik(requestId: string): Promise<TraceOpikResponse> {
    return apiClient.get<TraceOpikResponse>(
      `/api/admin/traces/${encodeURIComponent(requestId)}/opik`,
    );
  },
};
