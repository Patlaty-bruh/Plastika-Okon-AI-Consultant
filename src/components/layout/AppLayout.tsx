import { useEffect, useState } from 'react';
import { Outlet } from 'react-router-dom';
import { connectionService } from '../../api/services';
import { Sidebar } from './Sidebar';

/** Общий каркас: сайдбар + контент страницы. Статус ONLINE/OFFLINE определяется проверкой /health. */
export function AppLayout() {
  const [online, setOnline] = useState(true);

  useEffect(() => {
    let cancelled = false;
    connectionService
      .checkHealth()
      .then((health) => {
        if (!cancelled) setOnline(health.status !== 'down');
      })
      .catch(() => {
        if (!cancelled) setOnline(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <div className="app-shell">
      <Sidebar online={online} />
      <main className="main">
        <Outlet />
      </main>
    </div>
  );
}
