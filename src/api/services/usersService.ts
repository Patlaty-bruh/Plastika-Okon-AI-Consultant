import type {
  AddUserPayload,
  AdminUser,
  UserRequestsResponse,
  UserStatus,
  UpdateUserPayload,
  UsersListQuery,
  UsersListResponse,
} from '../../types/api';
import { apiClient } from '../client';

/** Сервис страницы «Пользователи»: список, добавление, блокировка, история запросов. */
export const usersService = {
  list(params: UsersListQuery, signal?: AbortSignal): Promise<UsersListResponse> {
    return apiClient.get<UsersListResponse>(
      '/api/admin/users',
      {
        search: params.search?.trim() || undefined,
        status: params.status && params.status !== 'all' ? params.status : undefined,
        page: params.page ?? 1,
        pageSize: params.pageSize ?? 7,
      },
      { signal },
    );
  },

  add(payload: AddUserPayload): Promise<AdminUser> {
    return apiClient.post<AdminUser>('/api/admin/users', payload);
  },

  update(id: string, payload: UpdateUserPayload): Promise<AdminUser> {
    return apiClient.patch<AdminUser>(
      `/api/admin/users/${encodeURIComponent(id)}`,
      payload,
    );
  },

  setStatus(id: string, status: UserStatus): Promise<AdminUser> {
    return apiClient.patch<AdminUser>(
      `/api/admin/users/${encodeURIComponent(id)}/status`,
      { status },
    );
  },

  requests(id: string, signal?: AbortSignal): Promise<UserRequestsResponse> {
    return apiClient.get<UserRequestsResponse>(
      `/api/admin/users/${encodeURIComponent(id)}/requests`,
      undefined,
      { signal },
    );
  },
};
