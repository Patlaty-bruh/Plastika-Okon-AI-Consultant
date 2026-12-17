import { NavLink } from 'react-router-dom';
import { StatusPill } from '../ui/Badge';
import { Icon, type IconName } from '../ui/Icon';

interface NavEntry {
  to: string;
  label: string;
  icon: IconName;
  end?: boolean;
}

const NAV: NavEntry[] = [
  { to: '/', label: 'Обзор', icon: 'overview', end: true },
  { to: '/users', label: 'Пользователи', icon: 'users' },
  { to: '/traces', label: 'Трассировка', icon: 'trace' },
  { to: '/errors', label: 'Ошибки', icon: 'alert' },
  { to: '/connection', label: 'Подключение', icon: 'connection' },
];

interface SidebarProps {
  online: boolean;
}

export function Sidebar({ online }: SidebarProps) {
  return (
    <aside className="sidebar">
      <div className="sidebar-brand">
        <div className="sidebar-brand-name">NEXUS</div>
        <div className="sidebar-brand-sub">AI OPERATIONS</div>
      </div>

      <nav className="sidebar-nav" aria-label="Основная навигация">
        {NAV.map((entry) => (
          <NavLink
            key={entry.to}
            to={entry.to}
            end={entry.end}
            className={({ isActive }) => `nav-item${isActive ? ' active' : ''}`}
            title={entry.label}
          >
            <Icon name={entry.icon} size={17} />
            <span>{entry.label}</span>
          </NavLink>
        ))}
      </nav>

      <div className="sidebar-footer">
        <div className="sidebar-footer-label">Подключение</div>
        <StatusPill online={online} />
      </div>
    </aside>
  );
}
