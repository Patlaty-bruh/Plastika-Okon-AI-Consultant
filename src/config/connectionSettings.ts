import { appConfig } from './env';

/** Параметры подключения к Backend'у (вводятся в разделе «Подключение»). */
export interface ConnectionSettings {
  apiUrl: string;
  port: string;
  apiKey: string;
}

export interface SavedConnectionState {
  settings: ConnectionSettings;
  autoconnect: boolean;
}

const STORAGE_KEY = 'consultant_admin_connection_v1';

export function defaultConnectionSettings(): ConnectionSettings {
  return {
    apiUrl: appConfig.defaultApiUrl,
    port: appConfig.defaultApiPort,
    apiKey: '',
  };
}

export function loadConnectionState(): SavedConnectionState {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as { settings?: Partial<ConnectionSettings>; autoconnect?: boolean };
      const settings: Partial<ConnectionSettings> = parsed.settings ?? {};
      return {
        settings: {
          apiUrl: typeof settings.apiUrl === 'string' ? settings.apiUrl : appConfig.defaultApiUrl,
          port: typeof settings.port === 'string' ? settings.port : appConfig.defaultApiPort,
          apiKey: typeof settings.apiKey === 'string' ? settings.apiKey : '',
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
