import { appConfig } from './env';

/** Параметры подключения к Backend'у (вводятся в разделе «Подключение»). */
export interface ConnectionSettings {
  apiUrl: string;
  port: string;
}

export interface SavedConnectionState {
  settings: ConnectionSettings;
  autoconnect: boolean;
}

// v2: из настроек убран API Key, а адрес по умолчанию — тот же сервер, что и у панели.
// Старые сохранённые настройки v1 (с адресом/ключом от прежней версии) игнорируются.
const STORAGE_KEY = 'consultant_admin_connection_v2';
const LEGACY_STORAGE_KEY = 'consultant_admin_connection_v1';

export function defaultConnectionSettings(): ConnectionSettings {
  return {
    apiUrl: appConfig.defaultApiUrl,
    port: appConfig.defaultApiPort,
  };
}

export function loadConnectionState(): SavedConnectionState {
  try {
    window.localStorage.removeItem(LEGACY_STORAGE_KEY);
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as { settings?: Partial<ConnectionSettings>; autoconnect?: boolean };
      const settings: Partial<ConnectionSettings> = parsed.settings ?? {};
      return {
        settings: {
          apiUrl: typeof settings.apiUrl === 'string' ? settings.apiUrl : appConfig.defaultApiUrl,
          port: typeof settings.port === 'string' ? settings.port : appConfig.defaultApiPort,
        },
        autoconnect: parsed.autoconnect !== false,
      };
    }
  } catch {
    // Приватный режим / повреждённые данные — используем значения по умолчанию.
  }
  return { settings: defaultConnectionSettings(), autoconnect: true };
}

export function saveConnectionState(state: SavedConnectionState): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  } catch {
    // Хранилище недоступно — параметры останутся только в памяти на время сессии.
  }
}
