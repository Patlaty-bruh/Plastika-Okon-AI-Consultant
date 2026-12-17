import { useEffect, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { useAsync } from '../hooks/useAsync';
import { useDebouncedValue } from '../hooks/useDebouncedValue';
import { tracesService } from '../api/services';
import { PageHeader } from '../components/layout/PageHeader';
import { Badge } from '../components/ui/Badge';
import { Button } from '../components/ui/Button';
import { Icon } from '../components/ui/Icon';
import { EmptyState, ErrorState, SkeletonLines } from '../components/ui/StateViews';
import { useToast } from '../components/ui/Toast';
import type { RequestStatus, TraceStep } from '../types/api';
import {
  formatDuration,
  formatNumber,
  formatTime,
  REQUEST_STATUS_LABEL,
  REQUEST_STATUS_TONE,
  STEP_STATUS_LABEL,
} from '../utils/format';

type StatusFilter = 'all' | RequestStatus;

function stepDurationClass(step: TraceStep): string {
  const parts = ['step-duration'];
  if (step.durationSec === null || step.status === 'skipped') parts.push('skipped');
  else if (step.status === 'error') parts.push('danger');
  else if (step.key === 'llm') parts.push('accent');
  return parts.join(' ');
}

export function TracesPage() {
  const { showToast } = useToast();
  const [searchParams, setSearchParams] = useSearchParams();
  const selectedId = searchParams.get('request');

  const [searchInput, setSearchInput] = useState('');
  const search = useDebouncedValue(searchInput.trim(), 350);
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all');
  const [opikUrl, setOpikUrl] = useState<string | null>(null);

  const traces = useAsync(
    (signal) => tracesService.list({ search, status: statusFilter, page: 1, pageSize: 50 }, signal),
    [search, statusFilter],
  );

  // При первой загрузке выбираем самый свежий запрос.
  useEffect(() => {
    if (selectedId) return;
    const first = traces.data?.items[0];
    if (first) {
      setSearchParams({ request: first.requestId }, { replace: true });
    }
  }, [selectedId, traces.data, setSearchParams]);

  const details = useAsync(
    (signal) => (selectedId ? tracesService.get(selectedId, signal) : Promise.resolve(null)),
    [selectedId],
  );

  useEffect(() => {
    setOpikUrl(details.data?.opikUrl ?? null);
    if (!selectedId) return undefined;
    let cancelled = false;
    tracesService
      .getOpik(selectedId)
      .then((response) => {
        if (!cancelled) setOpikUrl(response.url);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [selectedId, details.data]);

  const selectTrace = (requestId: string) => {
    setSearchParams({ request: requestId }, { replace: true });
  };

  const openOpik = () => {
    if (!opikUrl) {
      showToast('Трассировка Opik для этого запроса недоступна.', 'error');
      return;
    }
    window.open(opikUrl, '_blank', 'noopener,noreferrer');
  };

  const list = traces.data;
  const trace = details.data;

  return (
    <div className="page">
      <PageHeader title="Трассировка" subtitle="История запросов и путь обработки внутри системы" />

      <div className="toolbar">
        <div className="input-wrap">
          <Icon name="search" size={16} />
          <input
            className="input"
            value={searchInput}
            onChange={(event) => setSearchInput(event.target.value)}
            placeholder="Поиск по request ID или сообщению"
            aria-label="Поиск по запросам"
          />
        </div>
        <select
          className="select"
          value={statusFilter}
          onChange={(event) => setStatusFilter(event.target.value as StatusFilter)}
          aria-label="Фильтр по статусу"
        >
          <option value="all">Все статусы</option>
          <option value="success">Успешно</option>
          <option value="not_found">Не найдено</option>
          <option value="error">Ошибка</option>
        </select>
        <div className="spacer" />
        <Button
          variant="ghost"
          icon={<Icon name="external" size={15} />}
          onClick={openOpik}
          disabled={!trace}
        >
          Открыть Opik
        </Button>
      </div>

      <div className="traces-layout">
        <section className="card trace-list-card">
          <h2 className="trace-list-title">Последние запросы</h2>
          {traces.loading ? (
            <div style={{ padding: '8px 6px' }}>
              <SkeletonLines lines={6} height={44} />
            </div>
          ) : traces.error ? (
            <ErrorState message={traces.error} onRetry={traces.reload} compact />
          ) : list && list.items.length > 0 ? (
            <div className="trace-list">
              {list.items.map((item) => (
                <button
                  key={item.requestId}
                  type="button"
                  className={`trace-item${item.requestId === selectedId ? ' active' : ''}`}
                  onClick={() => selectTrace(item.requestId)}
                >
                  <div className="trace-item-top">
                    <span className="trace-item-id">#{item.requestId}</span>
                    <span className="trace-item-time">{formatTime(item.createdAt)}</span>
                  </div>
                  <div className="trace-item-message">{item.message}</div>
                  <Badge tone={REQUEST_STATUS_TONE[item.status]}>
                    {REQUEST_STATUS_LABEL[item.status]}
                  </Badge>
                </button>
              ))}
            </div>
          ) : (
            <EmptyState
              title="Запросы не найдены"
              text={
                search || statusFilter !== 'all'
                  ? 'Попробуйте изменить поисковый запрос или фильтр по статусу.'
                  : 'Пока нет обработанных запросов.'
              }
              compact
            />
          )}
        </section>

        <section className="card trace-detail-card">
          {!selectedId ? (
            <EmptyState
              title="Выберите запрос"
              text="Выберите запрос в списке слева, чтобы посмотреть путь его обработки."
            />
          ) : details.loading ? (
            <SkeletonLines lines={7} height={26} />
          ) : details.error ? (
            <ErrorState message={details.error} onRetry={details.reload} />
          ) : trace ? (
            <>
              <div className="trace-detail-head">
                <h2 className="trace-id">#{trace.requestId}</h2>
                <Badge tone={REQUEST_STATUS_TONE[trace.status]}>
                  {REQUEST_STATUS_LABEL[trace.status]}
                </Badge>
              </div>
              <p className="trace-message">{trace.message}</p>
              <div className="trace-meta">
                {trace.userName ? `Пользователь: ${trace.userName} · ` : ''}
                {formatTime(trace.createdAt)} · {formatDuration(trace.durationSec)}
              </div>

              <hr className="trace-divider" />

              <h3 className="section-title">Цепочка обработки</h3>
              <div className="steps">
                {trace.steps.map((step, index) => (
                  <div key={step.key} className="step">
                    <div className="step-num">{String(index + 1).padStart(2, '0')}</div>
                    <div>
                      <div className="step-title">{step.title}</div>
                      <div className="step-subtitle">{step.subtitle}</div>
                      {step.error ? <div className="step-error">{step.error}</div> : null}
                      {step.status === 'error' && !step.error ? (
                        <div className="step-error">{STEP_STATUS_LABEL.error}</div>
                      ) : null}
                    </div>
                    <div className={stepDurationClass(step)}>
                      {step.durationSec === null ? '—' : formatDuration(step.durationSec)}
                    </div>
                  </div>
                ))}
              </div>

              <div className="opik-box">
                <div className="opik-box-label">OPIK TRACE</div>
                <button type="button" className="link-accent" onClick={openOpik}>
                  Открыть трассировку в Opik <Icon name="external" size={14} />
                </button>
                <div className="opik-meta">
                  {trace.opikTraceId
                    ? `Trace ID: ${trace.opikTraceId} · Tokens: ${formatNumber(trace.tokensIn)} in / ${formatNumber(trace.tokensOut)} out`
                    : 'Трассировка Opik для этого запроса не найдена'}
                </div>
              </div>
            </>
          ) : (
            <EmptyState title="Запрос не найден" text="Возможно, он был удалён или ссылка устарела." />
          )}
        </section>
      </div>
    </div>
  );
}

