import { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { errorsService } from '../api/services';
import { PageHeader } from '../components/layout/PageHeader';
import { Badge } from '../components/ui/Badge';
import { Icon } from '../components/ui/Icon';
import { Pagination } from '../components/ui/Pagination';
import { EmptyState, ErrorState, SkeletonRows } from '../components/ui/StateViews';
import { useAsync } from '../hooks/useAsync';
import type { ErrorItem } from '../types/api';
import { formatDate, formatTime } from '../utils/format';

const PAGE_SIZE = 15;

const COMPONENTS: Array<{ value: string; label: string }> = [
  { value: '', label: 'Все компоненты' },
  { value: 'rag_agent', label: 'RAG Agent' },
  { value: 'llm', label: 'LLM' },
  { value: 'database', label: 'Database' },
  { value: 'telegram_send', label: 'Telegram' },
  { value: 'backend', label: 'Backend' },
  { value: 'queue', label: 'Queue' },
  { value: 'telegram_update', label: 'Telegram update' },
];

/** Человекочитаемое имя компонента. */
function componentLabel(component: string): string {
  const known = COMPONENTS.find((item) => item.value === component);
  if (known) return known.label;
  return component || 'Backend';
}

export function ErrorsPage() {
  const navigate = useNavigate();
  const [component, setComponent] = useState('');
  const [dateFrom, setDateFrom] = useState('');
  const [dateTo, setDateTo] = useState('');
  const [page, setPage] = useState(1);

  const errors = useAsync(
    (signal) =>
      errorsService.list(
        { component, dateFrom, dateTo, page, pageSize: PAGE_SIZE },
        signal,
      ),
    [component, dateFrom, dateTo, page],
  );

  const list = errors.data;
  const total = list?.total ?? 0;

  const openTrace = (item: ErrorItem) => {
    navigate(`/traces?request=${encodeURIComponent(item.requestId)}`);
  };

  return (
    <div className="page">
      <PageHeader title="Ошибки" subtitle="Технические ошибки обработки запросов" />

      <div className="toolbar">
        <select
          className="select"
          value={component}
          onChange={(event) => {
            setComponent(event.target.value);
            setPage(1);
          }}
          aria-label="Фильтр по компоненту"
        >
          {COMPONENTS.map((item) => (
            <option key={item.value} value={item.value}>
              {item.label}
            </option>
          ))}
        </select>
        <input
          className="input"
          type="date"
          value={dateFrom}
          onChange={(event) => {
            setDateFrom(event.target.value);
            setPage(1);
          }}
          aria-label="Дата с"
        />
        <input
          className="input"
          type="date"
          value={dateTo}
          onChange={(event) => {
            setDateTo(event.target.value);
            setPage(1);
          }}
          aria-label="Дата по"
        />
      </div>

      <section className="card">
        <div className="card-header">
          <h2 className="card-title">Ошибки</h2>
          {list ? <span className="card-subtitle">Всего: {total}</span> : null}
        </div>

        {errors.loading ? (
          <SkeletonRows rows={6} />
        ) : errors.error ? (
          <ErrorState message={errors.error} onRetry={errors.reload} />
        ) : list && list.items.length > 0 ? (
          <>
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th>Время</th>
                    <th>Компонент</th>
                    <th>Ошибка</th>
                    <th>Запрос</th>
                  </tr>
                </thead>
                <tbody>
                  {list.items.map((item, index) => (
                    <tr key={`${item.requestId}-${item.component}-${index}`}>
                      <td className="table-mono">
                        {formatDate(item.createdAt)} {formatTime(item.createdAt)}
                      </td>
                      <td>
                        <Badge tone="red">{componentLabel(item.component)}</Badge>
                      </td>
                      <td>
                        <div>{item.title || item.stageTitle || 'Ошибка обработки'}</div>
                        <div className="table-mono" style={{ opacity: 0.7 }}>
                          {item.message}
                        </div>
                      </td>
                      <td>
                        <button
                          type="button"
                          className="link-accent"
                          onClick={() => openTrace(item)}
                        >
                          #{item.requestId} <Icon name="trace" size={13} />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="table-footer">
              <span className="card-subtitle">
                Показано {list.items.length} из {total}
              </span>
              <Pagination page={page} pageSize={PAGE_SIZE} total={total} onChange={setPage} />
            </div>
          </>
        ) : (
          <EmptyState
            title="Ошибок нет"
            text={
              component || dateFrom || dateTo
                ? 'За выбранными фильтрами ошибок не найдено.'
                : 'Технических ошибок за всё время не зафиксировано.'
            }
          />
        )}
      </section>
    </div>
  );
}
