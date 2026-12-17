import type { ErrorsListQuery, ErrorsListResponse } from '../../types/api';
import { apiClient } from '../client';

/** Сервис раздела «Ошибки»: список ошибок, фильтр по компоненту и дате. */
export const errorsService = {
  list(params: ErrorsListQuery, signal?: AbortSignal): Promise<ErrorsListResponse> {
    return apiClient.get<ErrorsListResponse>(
      '/api/admin/errors',
      {
        component: params.component?.trim() || undefined,
        dateFrom: params.dateFrom || undefined,
        dateTo: params.dateTo || undefined,
        page: params.page ?? 1,
        pageSize: params.pageSize ?? 30,
      },
      { signal },
    );
  },
};
