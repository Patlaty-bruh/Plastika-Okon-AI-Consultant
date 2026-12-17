/**
 * Runtime-конфигурация приложения.
 * Источники (по приоритету):
 *  1. window.__ADMIN_CONFIG__ — файл /config.js (в Docker генерируется entrypoint'ом из env);
 *  2. переменные сборки VITE_* (см. .env.example);
 *  3. значения по умолчанию — Backend админ-панели на локальном хосте.
 *
 * Секретов здесь нет: API Key вводится пользователем в разделе «Подключение».
 */
export interface RuntimeConfig {
  apiUrl?: string;
  apiPort?: string;
}

declare global {
  interface Window {
    __ADMIN_CONFIG__?: RuntimeConfig;
  }
}

export interface AppConfig {
  defaultApiUrl: string;
  defaultApiPort: string;
}

export function getAppConfig(): AppConfig {
  const runtime = window.__ADMIN_CONFIG__ ?? {};
  const env = import.meta.env;

  return {
    defaultApiUrl: runtime.apiUrl ?? env.VITE_API_URL ?? 'http://localhost',
    defaultApiPort: String(runtime.apiPort ?? env.VITE_API_PORT ?? '8080'),
  };
}

export const appConfig = getAppConfig();
