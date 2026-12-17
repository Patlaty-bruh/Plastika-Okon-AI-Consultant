import type { ReactNode } from 'react';

export type BadgeTone = 'green' | 'red' | 'yellow' | 'purple' | 'gray';

interface BadgeProps {
  tone: BadgeTone;
  children: ReactNode;
}

export function Badge({ tone, children }: BadgeProps) {
  return <span className={`badge badge-${tone}`}>{children}</span>;
}

interface StatusPillProps {
  online: boolean;
  children?: ReactNode;
}

/** Пилюля ONLINE/OFFLINE в подвале сайдбара / разделе «Подключение». */
export function StatusPill({ online, children }: StatusPillProps) {
  return (
    <span className={`status-pill${online ? '' : ' offline'}`}>
      {children ?? (online ? 'ONLINE' : 'OFFLINE')}
    </span>
  );
}
