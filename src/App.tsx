import { Navigate, Route, Routes } from 'react-router-dom';
import { AppLayout } from './components/layout/AppLayout';
import { ToastProvider } from './components/ui/Toast';
import { ConnectionPage } from './pages/ConnectionPage';
import { ErrorsPage } from './pages/ErrorsPage';
import { OverviewPage } from './pages/OverviewPage';
import { TracesPage } from './pages/TracesPage';
import { UsersPage } from './pages/UsersPage';

export function App() {
  return (
    <ToastProvider>
      <Routes>
        <Route element={<AppLayout />}>
          <Route index element={<OverviewPage />} />
          <Route path="users" element={<UsersPage />} />
          <Route path="traces" element={<TracesPage />} />
          <Route path="errors" element={<ErrorsPage />} />
          <Route path="connection" element={<ConnectionPage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Route>
      </Routes>
    </ToastProvider>
  );
}
