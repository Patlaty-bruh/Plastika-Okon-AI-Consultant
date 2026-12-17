import { useState } from 'react';
import { dashboardService } from '../api/services';
import { ActivityChart } from '../components/charts/ActivityChart';
import { PageHeader } from '../components/layout/PageHeader';
import { Avatar } from '../components/ui/Avatar';
import { Badge, type BadgeTone } from '../components/ui/Badge';
import { Icon } from '../components/ui/Icon';
import { EmptyState, ErrorState, SkeletonLines } from '../components/ui/StateViews';
import { useAsync } from '../hooks/useAsync';
import type { DashboardPeriod, ServiceState } from '../types/api';
import {
  formatDuration,
  formatNumber,
  formatPercent,
  formatTokensCompact,
  formatUsd,
} from '../utils/format';

const PERIODS: Array<{ value: DashboardPeriod; label: string }> = [
  { value: 'today', label: 'Сегодня' },
  { value: '7d', label: '7 дней' },
  { value: '30d', label: '30 дней' },
];

const ACTIVITY_LABEL: Record<DashboardPeriod, string> = {
  today: 'Запросы по часам',
  '7d': 'Запросы по дням',
  '30d': 'Запросы по дням',
};

const SERVICE_STATUS: Record<ServiceState, { label: string; tone: BadgeTone }> = {
  online: { label: 'Online', tone: 'green' },
  degraded: { label: 'Degraded', tone: 'yellow' },
  offline: { label: 'Offline', tone: 'red' },
};

/** Тон текста изменения: «+» — рост, «−» — падение; для времени ответа падение — это хорошо. */
function changeTone(text: string, invert = false): string {
  const trimmed = text.trim();
  if (trimmed.startsWith('+')) return invert ? 'negative' : 'positive';
  if (trimmed.startsWith('-') || trimmed.startsWith('−')) return invert ? 'positive' : 'negative';
  return 'neutral';
}

function formatResourceValue(value: number, total: number, unit: string): string {
  const used = value.toLocaleString('ru-RU', { maximumFractionDigits: 1 });
  const all = total.toLocaleString('ru-RU', { maximumFractionDigits: 1 });
  const suffix = unit === '%' ? '%' : ` ${unit}`;
  return `${used} / ${all}${suffix}`;
}

export function OverviewPage() {
  const [period, setPeriod] = useState<DashboardPeriod>('today');

  const summary = useAsync((signal) => dashboardService.getSummary(period, signal), [period]);
  const activity = useAsync((signal) => dashboardService.getActivity(period, signal), [period]);
  const costs = useAsync((signal) => dashboardService.getCosts(signal), []);
  const monitoring = useAsync((signal) => dashboardService.getMonitoring(signal), []);

  const s = summary.data;

  return (
    <div className="page">
      <PageHeader
        title="Обзор"
        subtitle="Статистика и состояние RAG-бота"
        actions={
          <div className="segmented" role="group" aria-label="Период">
            {PERIODS.map((item) => (
              <button
                key={item.value}
                type="button"
                className={`segmented-btn${period === item.value ? ' active' : ''}`}
                onClick={() => setPeriod(item.value)}
              >
                {item.label}
              </button>
            ))}
          </div>
        }
      />

      {summary.error ? (
        <div className="card" style={{ marginBottom: 16 }}>
          <ErrorState message={summary.error} onRetry={summary.reload} compact />
        </div>
      ) : (
        <div className="stat-grid">
          <div className="stat-card">
            <div className="stat-label">Всего запросов</div>
            {summary.loading || !s ? (
              <div className="skeleton" style={{ height: 34, width: 110, marginTop: 8 }} />
            ) : (
              <>
                <div className="stat-value">{formatNumber(s.totalRequests)}</div>
                {s.changes.totalRequests ? (
                  <div className={`stat-change ${changeTone(s.changes.totalRequests)}`}>
                    {s.changes.totalRequests}
                  </div>
                ) : (
                  <div className="stat-change neutral">За выбранный период</div>
                )}
              </>
            )}
          </div>

          <div className="stat-card">
            <div className="stat-label">Уникальные пользователи</div>
            {summary.loading || !s ? (
              <div className="skeleton" style={{ height: 34, width: 70, marginTop: 8 }} />
            ) : (
              <>
                <div className="stat-value">{formatNumber(s.uniqueUsers)}</div>
                <div className="stat-change neutral">За выбранный период</div>
              </>
            )}
          </div>

          <div className="stat-card">
            <div className="stat-label">Среднее время ответа</div>
            {summary.loading || !s ? (
              <div className="skeleton" style={{ height: 34, width: 90, marginTop: 8 }} />
            ) : (
              <>
                <div className="stat-value">{formatDuration(s.avgResponseTimeSec, 1)}</div>
                {s.changes.avgResponseTime ? (
                  <div className={`stat-change ${changeTone(s.changes.avgResponseTime, true)}`}>
                    {s.changes.avgResponseTime}
                  </div>
                ) : (
                  <div className="stat-change neutral">За выбранный период</div>
                )}
              </>
            )}
          </div>

          <div className="stat-card">
            <div className="stat-label">Не найдено информации</div>
            {summary.loading || !s ? (
              <div className="skeleton" style={{ height: 34, width: 80, marginTop: 8 }} />
            ) : (
              <>
                <div className="stat-value">{formatPercent(s.notFoundPercent)}</div>
                <div className="stat-change neutral">
                  {formatNumber(s.notFoundCount)} запросов
                </div>
              </>
            )}
          </div>
        </div>
      )}

      <div className="overview-grid">
        <section className="card">
          <div className="card-header">
            <h2 className="card-title">Активность запросов</h2>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
              <span className="card-subtitle">{ACTIVITY_LABEL[period]}</span>
              {activity.data ? (
                <Badge tone="purple">{formatNumber(activity.data.total)} запроса</Badge>
              ) : null}
            </div>
          </div>
          {activity.loading ? (
            <SkeletonLines lines={4} height={140} />
          ) : activity.error ? (
            <ErrorState message={activity.error} onRetry={activity.reload} compact />
          ) : activity.data ? (
            <ActivityChart points={activity.data.points} />
          ) : (
            <EmptyState title="Нет данных об активности" compact />
          )}
        </section>

        <section className="card">
          <div className="card-header">
            <h2 className="card-title">Расходы на LLM</h2>
          </div>
          {costs.loading ? (
            <SkeletonLines lines={4} />
          ) : costs.error ? (
            <ErrorState message={costs.error} onRetry={costs.reload} compact />
          ) : costs.data ? (
            <>
              <div className="costs-total">{formatUsd(costs.data.totalCostUsd)}</div>
              <div className="costs-period">{costs.data.periodLabel}</div>
              <div className="cost-row">
                <span>Входные токены</span>
                <span>{formatTokensCompact(costs.data.inputTokens)}</span>
              </div>
              <div className="cost-row">
                <span>Выходные токены</span>
                <span>{formatTokensCompact(costs.data.outputTokens)}</span>
              </div>
              <div className="cost-row">
                <span>Средняя цена запроса</span>
                <span>{formatUsd(costs.data.avgCostPerRequestUsd)}</span>
              </div>
            </>
          ) : null}
        </section>
      </div>

      <div className="bottom-grid">
        <section className="card">
          <div className="card-header">
            <h2 className="card-title">Мониторинг системы</h2>
          </div>
          {monitoring.loading ? (
            <SkeletonLines lines={5} />
          ) : monitoring.error ? (
            <ErrorState message={monitoring.error} onRetry={monitoring.reload} compact />
          ) : monitoring.data ? (
            <>
              <div className="monitoring-list">
                {monitoring.data.services.map((service) => {
                  const view = SERVICE_STATUS[service.status];
                  return (
                    <div key={service.key} className="service-row">
                      <span>{service.name}</span>
                      <Badge tone={view.tone}>{view.label}</Badge>
                    </div>
                  );
                })}
              </div>
              <div className="resource-rows">
                {monitoring.data.cpu ? (
                  <div className="resource-row">
                    <span className="resource-name">CPU</span>
                    <div className="resource-bar">
                      <span style={{ width: `${Math.min(100, monitoring.data.cpu.percent)}%` }} />
                    </div>
                    <span className="resource-value">
                      {formatResourceValue(
                        monitoring.data.cpu.used,
                        monitoring.data.cpu.total,
                        monitoring.data.cpu.unit,
                      )}
                    </span>
                  </div>
                ) : null}
                {monitoring.data.ram ? (
                  <div className="resource-row">
                    <span className="resource-name">RAM</span>
                    <div className="resource-bar">
                      <span style={{ width: `${Math.min(100, monitoring.data.ram.percent)}%` }} />
                    </div>
                    <span className="resource-value">
                      {formatResourceValue(
                        monitoring.data.ram.used,
                        monitoring.data.ram.total,
                        monitoring.data.ram.unit,
                      )}
                    </span>
                  </div>
                ) : null}
                {!monitoring.data.cpu && !monitoring.data.ram ? (
                  <div className="queue-label">Метрики CPU/RAM недоступны</div>
                ) : null}
              </div>
            </>
          ) : null}
        </section>

        <section className="card">
          <div className="card-header">
            <h2 className="card-title">Очередь</h2>
          </div>
          {monitoring.loading ? (
            <SkeletonLines lines={4} />
          ) : monitoring.error ? (
            <ErrorState message={monitoring.error} onRetry={monitoring.reload} compact />
          ) : monitoring.data ? (
            <>
              <div className="queue-size">{formatNumber(monitoring.data.queue.size)}</div>
              <div className="queue-label">Ожидают обработки</div>
              <div className="queue-row">
                <span>Активные задачи</span>
                <strong className="accent">{monitoring.data.queue.activeTasks}</strong>
              </div>
              <div className="queue-row">
                <span>Среднее ожидание</span>
                <strong>{formatDuration(monitoring.data.queue.avgWaitSec, 1)}</strong>
              </div>
              <div className="queue-row">
                <span>Успешные запросы</span>
                <strong>{s ? formatNumber(s.successRequests) : '—'}</strong>
              </div>
              <div className="queue-row">
                <span>Технические ошибки</span>
                <strong style={{ color: s && s.technicalErrors > 0 ? '#ff8a8e' : undefined }}>
                  {s ? formatNumber(s.technicalErrors) : '—'}
                </strong>
              </div>
            </>
          ) : null}
        </section>

        <section className="card">
          <div className="card-header">
            <h2 className="card-title">Активные пользователи</h2>
          </div>
          {monitoring.loading ? (
            <SkeletonLines lines={4} />
          ) : monitoring.error ? (
            <ErrorState message={monitoring.error} onRetry={monitoring.reload} compact />
          ) : monitoring.data && monitoring.data.topUsers.length > 0 ? (
            <div className="top-users">
              {monitoring.data.topUsers.map((user) => (
                <div key={user.id} className="top-user">
                  <Avatar name={user.name} />
                  <div className="top-user-info">
                    <div className="top-user-name">{user.name}</div>
                    <div className="top-user-username">@{user.username}</div>
                  </div>
                  <div className="top-user-count">{formatNumber(user.requests)}</div>
                </div>
              ))}
            </div>
          ) : (
            <EmptyState title="Нет активных пользователей" compact />
          )}
        </section>
      </div>

      {(summary.error || activity.error || costs.error || monitoring.error) && !summary.loading ? (
        <div
          className="check-hint"
          style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}
        >
          <span>
            <Icon name="alert" size={13} style={{ verticalAlign: '-2px', marginRight: 6 }} />
            Часть данных недоступна. Проверьте подключение к Backend в разделе «Подключение».
          </span>
          <button
            type="button"
            className="link-accent"
            onClick={() => {
              summary.reload();
              activity.reload();
              costs.reload();
              monitoring.reload();
            }}
          >
            <Icon name="refresh" size={13} /> Обновить всё
          </button>
        </div>
      ) : null}
    </div>
  );
}
