import { useCallback, useEffect, useState } from 'react';
import { connectionService } from '../api/services';
import { errorMessage } from '../hooks/useAsync';
import {
  defaultConnectionSettings,
  loadConnectionState,
  saveConnectionState,
  type ConnectionSettings,
} from '../config/connectionSettings';
import { PageHeader } from '../components/layout/PageHeader';
import { Badge } from '../components/ui/Badge';
import { Button } from '../components/ui/Button';
import { Icon } from '../components/ui/Icon';
import { useToast } from '../components/ui/Toast';
import type { ServiceStatus } from '../types/api';
import { formatLastCheck } from '../utils/format';

interface FieldErrors {
  apiUrl?: string;
  port?: string;
}

function validate(settings: ConnectionSettings): FieldErrors {
  const errors: FieldErrors = {};
  const url = settings.apiUrl.trim();
  if (!url) {
    // Пустой адрес — тот же origin, что и админ-панель (Docker: nginx проксирует /api/).
  } else {
    try {
      const parsed = new URL(url);
      if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
        errors.apiUrl = 'Адрес должен начинаться с http:// или https://';
      }
    } catch {
      errors.apiUrl = 'Некорректный адрес. Пример: http://localhost';
    }
  }
  const portValue = settings.port.trim();
  if (portValue) {
    const portNumber = Number(portValue);
    if (!Number.isInteger(portNumber) || portNumber < 1 || portNumber > 65535) {
      errors.port = 'Порт — целое число от 1 до 65535.';
    }
  }
  return errors;
}

export function ConnectionPage() {
  const { showToast } = useToast();
  const [initial] = useState(() => loadConnectionState());

  const [apiUrl, setApiUrl] = useState(initial.settings.apiUrl);
  const [port, setPort] = useState(initial.settings.port);
  const [autoconnect, setAutoconnect] = useState(initial.autoconnect);

  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});
  const [checking, setChecking] = useState(false);
  const [connected, setConnected] = useState<boolean | null>(null);
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const [lastCheckAt, setLastCheckAt] = useState<string | null>(null);
  const [services, setServices] = useState<ServiceStatus[] | null>(null);
  const [now, setNow] = useState(() => new Date());

  const currentSettings = useCallback(
    (): ConnectionSettings => ({
      apiUrl: apiUrl.trim(),
      port: port.trim(),
    }),
    [apiUrl, port],
  );

  const runCheck = useCallback(
    async (silent = false) => {
      const settings = currentSettings();
      const errors = validate(settings);
      setFieldErrors(errors);
      if (errors.apiUrl || errors.port) {
        if (!silent) showToast('Проверьте правильность адреса и порта.', 'error');
        return;
      }

      saveConnectionState({ settings, autoconnect });
      setChecking(true);
      setConnectionError(null);
      try {
        await connectionService.checkHealth();
        setConnected(true);
        setLastCheckAt(new Date().toISOString());
        setNow(new Date());
        try {
          const health = await connectionService.checkServices();
          setServices(health.services);
        } catch {
          setServices(null);
        }
        if (!silent) showToast('Соединение установлено.', 'success');
      } catch (error) {
        setConnected(false);
        setServices(null);
        setConnectionError(errorMessage(error));
        setLastCheckAt(new Date().toISOString());
        setNow(new Date());
        if (!silent) showToast('Не удалось подключиться к Backend.', 'error');
      } finally {
        setChecking(false);
      }
    },
    [currentSettings, autoconnect, showToast],
  );

  // Автоподключение при открытии страницы: если сохранены параметры и включён автоподключатель.
  useEffect(() => {
    if (!initial.autoconnect) return;
    if (!initial.settings.apiUrl.trim() || !initial.settings.port.trim()) return;
    void runCheck(true);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const onToggleAutoconnect = (value: boolean) => {
    setAutoconnect(value);
    const settings = currentSettings();
    saveConnectionState({ settings, autoconnect: value });
    showToast(value ? 'Автоподключение включено.' : 'Автоподключение выключено.', 'info');
  };

  return (
    <div className="page">
      <PageHeader title="Подключение" subtitle="Настройка соединения с Backend админ-панели" />

      <div className="connection-grid">
        <section className="connection-card card">
          <h2 className="connection-card-title">Параметры подключения</h2>
          <p className="connection-card-subtitle">
            Укажите адрес API админ-панели (FastAPI).
          </p>

          <div className="form-stack">
            <div className="field">
              <label className="field-label" htmlFor="conn-api-url">
                API URL
              </label>
              <input
                id="conn-api-url"
                className={`input${fieldErrors.apiUrl ? ' invalid' : ''}`}
                value={apiUrl}
                onChange={(event) => setApiUrl(event.target.value)}
                placeholder="http://localhost (пусто — тот же сервер, что и панель)"
                autoComplete="off"
              />
              {fieldErrors.apiUrl ? <div className="field-error">{fieldErrors.apiUrl}</div> : null}
            </div>

            <div className="field">
              <label className="field-label" htmlFor="conn-port">
                Порт
              </label>
              <input
                id="conn-port"
                className={`input input-port${fieldErrors.port ? ' invalid' : ''}`}
                value={port}
                onChange={(event) => setPort(event.target.value)}
                placeholder={defaultConnectionSettings().port}
                inputMode="numeric"
                autoComplete="off"
              />
              {fieldErrors.port ? <div className="field-error">{fieldErrors.port}</div> : null}
            </div>

            <div className="check-row">
              <Button variant="primary" onClick={() => void runCheck(false)} loading={checking}>
                Проверить подключение
              </Button>
            </div>

            {(connected !== null || connectionError) && (
              <div className="check-result">
                {connected ? (
                  <Badge tone="green">Соединение установлено</Badge>
                ) : (
                  <Badge tone="red">Соединение не установлено</Badge>
                )}
              </div>
            )}
            {connectionError ? <div className="field-error">{connectionError}</div> : null}
            {lastCheckAt ? (
              <div className="check-hint">Последняя проверка: {formatLastCheck(lastCheckAt, now)}</div>
            ) : (
              <div className="check-hint">Последняя проверка: ещё не выполнялась</div>
            )}

            {services && services.length > 0 ? (
              <div className="services-list">
                {services.map((service) => (
                  <Badge
                    key={service.key}
                    tone={
                      service.status === 'online'
                        ? 'green'
                        : service.status === 'degraded'
                          ? 'yellow'
                          : 'red'
                    }
                  >
                    {service.name}:{' '}
                    {service.status === 'online'
                      ? 'Online'
                      : service.status === 'degraded'
                        ? 'Degraded'
                        : 'Offline'}
                  </Badge>
                ))}
              </div>
            ) : null}
          </div>
        </section>

        <aside className="hint-card">
          <h2 className="connection-card-title" style={{ margin: 0 }}>
            Подсказка
          </h2>

          <div>
            <div className="hint-block-title">Локальный запуск</div>
            <p className="hint-text">
              Если админ-панель запущена локально (npm run dev), Backend админ-панели доступен по адресу
              http://localhost:8080. В Docker (http://localhost:8081) оставь поля пустыми — панель
              обращается к тому же серверу.
            </p>
            <pre className="code-block">http://localhost:8080</pre>
          </div>

          <hr className="hint-divider" />

          <div>
            <div className="hint-block-title">Удалённый сервер</div>
            <p className="hint-text">
              Укажи доступный адрес сервера и порт Backend. Адрес API бота (8000) здесь указывать не нужно.
              Для удалённого подключения используй HTTPS или VPN.
            </p>
          </div>

          <hr className="hint-divider" />

          <div>
            <div className="hint-block-title">Безопасность</div>
            <p className="hint-text">
              Не публикуй административный API в открытом интернете без авторизации.
            </p>
          </div>
        </aside>
      </div>

      <section className="card autoconnect-card">
        <div className="autoconnect-text">
          <h2 className="connection-card-title">Автоподключение</h2>
          <p className="connection-card-subtitle" style={{ marginBottom: 8 }}>
            При запуске контейнера админка автоматически проверяет сохранённые параметры и
            подключается к Backend.
          </p>
          <Badge tone={autoconnect ? 'green' : 'gray'}>
            {autoconnect ? 'Автоподключение включено' : 'Автоподключение выключено'}
          </Badge>
        </div>
        <label className="switch" title="Автоподключение">
          <input
            type="checkbox"
            checked={autoconnect}
            onChange={(event) => onToggleAutoconnect(event.target.checked)}
            aria-label="Автоподключение"
          />
          <span className="switch-track" />
          <span className="field-hint">
            <Icon name="refresh" size={13} style={{ verticalAlign: '-2px', marginRight: 4 }} />
            Проверять при запуске
          </span>
        </label>
      </section>
    </div>
  );
}
