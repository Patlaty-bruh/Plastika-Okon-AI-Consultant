import type { RequestStatus, TraceStepStatus, UserStatus } from '../types/api';

const NON_BREAKING_SPACE = /\u00a0/g;

/** 1284 → «1 284». */
export function formatNumber(value: number): string {
  return Math.round(value).toLocaleString('ru-RU').replace(NON_BREAKING_SPACE, ' ');
}

function decimal(value: number, digits: number): string {
  return value.toFixed(digits).replace('.', ',');
}

/** 2840000 → «2,84 млн», 486000 → «486 тыс.». */
export function formatTokensCompact(value: number): string {
  if (value >= 1_000_000) return `${decimal(value / 1_000_000, 2)} млн`;
  if (value >= 1_000) return `${decimal(value / 1_000, 0)} тыс.`;
  return formatNumber(value);
}

/** 3.42 → «3,42 сек». */
export function formatDuration(seconds: number, digits = 2): string {
  return `${decimal(seconds, digits)} сек`;
}

/** 7.2 → «7,2%». */
export function formatPercent(value: number, digits = 1): string {
  return `${decimal(value, digits)}%`;
}

/** 18.42 → «$ 18.42» (как в макете), 0.014 → «$ 0.014». */
export function formatUsd(value: number | null | undefined): string {
  if (value === null || value === undefined || Number.isNaN(value)) return '—';
  const digits = value !== 0 && Math.abs(value) < 0.1 ? 3 : 2;
  return `$ ${value.toFixed(digits)}`;
}

function pad2(value: number): string {
  return String(value).padStart(2, '0');
}

/** ISO → «08:42:16». */
export function formatTime(iso: string): string {
  const date = new Date(iso);
  return `${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}`;
}

/** ISO → «12.12.2026». */
export function formatDate(iso: string): string {
  const date = new Date(iso);
  return `${pad2(date.getDate())}.${pad2(date.getMonth() + 1)}.${date.getFullYear()}`;
}

/** ISO → «только что», «2 мин назад», «1 ч назад», «Вчера», «3 дня назад». */
export function formatRelativeTime(iso: string | null, now: Date = new Date()): string {
  if (!iso) return '—';
  const date = new Date(iso);
  const diffMs = now.getTime() - date.getTime();
  if (diffMs < 60_000) return 'только что';
  const minutes = Math.floor(diffMs / 60_000);
  if (minutes < 60) return `${minutes} мин назад`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} ч назад`;
  const days = Math.floor(hours / 24);
  if (days === 1) return 'Вчера';
  if (days > 30) return formatDate(iso);
  const mod10 = days % 10;
  const mod100 = days % 100;
  let word = 'дней';
  if (mod10 === 1 && mod100 !== 11) word = 'день';
  else if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) word = 'дня';
  return `${days} ${word} назад`;
}

/** «Последняя проверка: только что» / «5 минут назад» для раздела «Подключение». */
export function formatLastCheck(iso: string | null, now: Date = new Date()): string {
  if (!iso) return 'ещё не выполнялась';
  const diffSec = Math.max(0, Math.floor((now.getTime() - new Date(iso).getTime()) / 1000));
  if (diffSec < 60) return 'только что';
  const minutes = Math.floor(diffSec / 60);
  if (minutes < 60) return `${minutes} мин назад`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} ч назад`;
  return formatDate(iso);
}

export const REQUEST_STATUS_LABEL: Record<RequestStatus, string> = {
  success: 'Успешно',
  not_found: 'Не найдено',
  error: 'Ошибка',
};

export const REQUEST_STATUS_TONE: Record<RequestStatus, 'green' | 'yellow' | 'red'> = {
  success: 'green',
  not_found: 'yellow',
  error: 'red',
};

export const USER_STATUS_LABEL: Record<UserStatus, string> = {
  active: 'Активен',
  blocked: 'Заблокирован',
};

export const STEP_STATUS_LABEL: Record<TraceStepStatus, string> = {
  success: 'Успешно',
  error: 'Ошибка',
  skipped: 'Пропущен',
};

/** Первая буква имени для аватара. */
export function avatarLetter(name: string): string {
  return (name.trim()[0] ?? '?').toUpperCase();
}

/** Цвет аватара детерминирован по имени. */
export function avatarTone(name: string): number {
  let hash = 0;
  for (let i = 0; i < name.length; i += 1) hash = (hash + name.charCodeAt(i)) % 6;
  return hash;
}
