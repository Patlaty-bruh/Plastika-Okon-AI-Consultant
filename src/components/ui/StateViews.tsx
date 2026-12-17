import { Button } from './Button';
import { Icon } from './Icon';

interface ErrorStateProps {
  message: string;
  onRetry?: () => void;
  compact?: boolean;
}

export function ErrorState({ message, onRetry, compact = false }: ErrorStateProps) {
  return (
    <div className="state-block" style={compact ? { padding: '22px 12px' } : undefined}>
      <Icon name="alert" size={24} />
      <div className="state-title">Не удалось загрузить данные</div>
      <div className="state-text">{message}</div>
      {onRetry ? (
        <Button size="sm" variant="ghost" icon={<Icon name="refresh" size={14} />} onClick={onRetry}>
          Повторить
        </Button>
      ) : null}
    </div>
  );
}

interface EmptyStateProps {
  title: string;
  text?: string;
  compact?: boolean;
}

export function EmptyState({ title, text, compact = false }: EmptyStateProps) {
  return (
    <div className="state-block" style={compact ? { padding: '26px 12px' } : undefined}>
      <Icon name="inbox" size={26} />
      <div className="state-title">{title}</div>
      {text ? <div className="state-text">{text}</div> : null}
    </div>
  );
}

interface SkeletonLinesProps {
  lines?: number;
  height?: number;
}

export function SkeletonLines({ lines = 3, height = 14 }: SkeletonLinesProps) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
      {Array.from({ length: lines }, (_, index) => (
        <div
          key={index}
          className="skeleton"
          style={{ height, width: `${100 - (index % 3) * 16}%` }}
        />
      ))}
    </div>
  );
}

interface SkeletonRowsProps {
  rows?: number;
}

export function SkeletonRows({ rows = 5 }: SkeletonRowsProps) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 14, padding: '8px 0' }}>
      {Array.from({ length: rows }, (_, index) => (
        <div key={index} style={{ display: 'flex', alignItems: 'center', gap: 14 }}>
          <div className="skeleton" style={{ width: 34, height: 34, borderRadius: '50%' }} />
          <div style={{ flex: 1, display: 'flex', flexDirection: 'column', gap: 7 }}>
            <div className="skeleton" style={{ height: 12, width: '32%' }} />
            <div className="skeleton" style={{ height: 10, width: '20%' }} />
          </div>
          <div className="skeleton" style={{ height: 12, width: 70 }} />
          <div className="skeleton" style={{ height: 20, width: 80, borderRadius: 999 }} />
          <div className="skeleton" style={{ height: 12, width: 50 }} />
        </div>
      ))}
    </div>
  );
}
