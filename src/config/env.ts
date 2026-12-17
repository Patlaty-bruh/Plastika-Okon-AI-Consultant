import type { ApiMode } from '../types/api';

/**
 * Runtime-конфигурация приложения.
 * Источники (по приоритету):
 *  1. window.__ADMIN_CONFIG__ — файл /config.js (в Docker генерируется entrypoint'ом из env);
 *  2. переменные сборки VITE_* (см. .env.example);
 *  3. значения по умолчанию (mock-режим, чтобы приложение работало без Backend'а).
 *
 * Секретов здесь нет: API Key вводится пользователем в разделе «Подключение».
 */
export interface RuntimeConfig {
  apiMode?: ApiMode;
  apiUrl?: string;
  apiPort?: string;
  /** Принудительно возвращать ошибку из Mock API (для проверки error-состояний). */
  mockForceError?: boolean;
  /** Искусственная задержка ответов Mock API, мс. */
  mockDelayMs?: number;
}

declare global {
  interface Window {
    __ADMIN_CONFIG__?: RuntimeConfig;
  }
}

function normalizeMode(value: unknown): ApiMode {
  return value === 'real' ? 'real' : 'mock';
}

export interface AppConfig {
  apiMode: ApiMode;
  defaultApiUrl: string;
  defaultApiPort: string;
  mockForceError: boolean;
  mockDelayMs: number;
}

export function getAppConfig(): AppConfig {
  const runtime = window.__ADMIN_CONFIG__ ?? {};
  const env = import.meta.env;

  const apiMode = normalizeMode(runtime.apiMode ?? env.VITE_API_MODE ?? 'mock');
  const defaultApiUrl =
    runtime.apiUrl ?? env.VITE_API_URL ?? 'http://host.docker.internal';
  const defaultApiPort = String(runtime.apiPort ?? env.VITE_API_PORT ?? '8000');

  return {
    apiMode,
    defaultApiUrl,
    defaultApiPort,
    mockForceError: Boolean(runtime.mockForceError ?? env.VITE_MOCK_FORCE_ERROR === 'true'),
    mockDelayMs: Number(runtime.mockDelayMs ?? env.VITE_MOCK_DELAY_MS ?? 450),
  };
}

export const appConfig = getAppConfig();
