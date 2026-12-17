import { Icon } from './Icon';

interface PaginationProps {
  page: number;
  pageSize: number;
  total: number;
  onChange: (page: number) => void;
}

type PageToken = number | 'ellipsis-left' | 'ellipsis-right';

/** Список страниц с многоточиями: 1 … 4 5 [6] 7 8 … 13. */
function buildTokens(totalPages: number, current: number): PageToken[] {
  if (totalPages <= 7) {
    return Array.from({ length: totalPages }, (_, index) => index + 1);
  }
  const tokens: PageToken[] = [1];
  const start = Math.max(2, current - 1);
  const end = Math.min(totalPages - 1, current + 1);
  if (start > 2) tokens.push('ellipsis-left');
  for (let page = start; page <= end; page += 1) tokens.push(page);
  if (end < totalPages - 1) tokens.push('ellipsis-right');
  tokens.push(totalPages);
  return tokens;
}

export function Pagination({ page, pageSize, total, onChange }: PaginationProps) {
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  if (totalPages <= 1) return null;
  const tokens = buildTokens(totalPages, page);

  return (
    <nav className="pagination" aria-label="Пагинация">
      <button
        type="button"
        className="pagination-btn"
        disabled={page <= 1}
        onClick={() => onChange(page - 1)}
        aria-label="Предыдущая страница"
      >
        <Icon name="chevron-left" size={14} />
      </button>
      {tokens.map((token) =>
        typeof token === 'number' ? (
          <button
            key={token}
            type="button"
            className={`pagination-btn${token === page ? ' active' : ''}`}
            onClick={() => onChange(token)}
            aria-current={token === page ? 'page' : undefined}
          >
            {token}
          </button>
        ) : (
          <span key={token} className="pagination-ellipsis">
            …
          </span>
        ),
      )}
      <button
        type="button"
        className="pagination-btn"
        disabled={page >= totalPages}
        onClick={() => onChange(page + 1)}
        aria-label="Следующая страница"
      >
        <Icon name="chevron-right" size={14} />
      </button>
    </nav>
  );
}
