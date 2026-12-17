import type {
  DashboardActivity,
  DashboardCosts,
  DashboardMonitoring,
  DashboardPeriod,
  DashboardSummary,
} from '../../types/api';
import { apiClient } from '../client';

/** Сервис страницы «Обзор»: сводка, активность, расходы, мониторинг. */
export const dashboardService = {
  getSummary(period: DashboardPeriod, signal?: AbortSignal): Promise<DashboardSummary> {
    return apiClient.get<DashboardSummary>(
      '/api/admin/dashboard/summary',
      { period },
      { signal },
    );
  },

  getActivity(period: DashboardPeriod, signal?: AbortSignal): Promise<DashboardActivity> {
    return apiClient.get<DashboardActivity>(
      '/api/admin/dashboard/activity',
      { period },
      { signal },
    );
  },

  getCosts(signal?: AbortSignal): Promise<DashboardCosts> {
    return apiClient.get<DashboardCosts>('/api/admin/dashboard/costs', undefined, { signal });
  },

  getMonitoring(signal?: AbortSignal): Promise<DashboardMonitoring> {
    return apiClient.get<DashboardMonitoring>('/api/admin/dashboard/monitoring', undefined, {
      signal,
    });
  },
};
