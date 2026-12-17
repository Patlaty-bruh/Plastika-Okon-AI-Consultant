import { useEffect, useLayoutEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { createPortal } from 'react-dom';
import { errorMessage } from '../hooks/useAsync';
import { useAsync } from '../hooks/useAsync';
import { useDebouncedValue } from '../hooks/useDebouncedValue';
import { usersService } from '../api/services';
import { PageHeader } from '../components/layout/PageHeader';
import { Avatar } from '../components/ui/Avatar';
import { Badge } from '../components/ui/Badge';
import { Button } from '../components/ui/Button';
import { Icon } from '../components/ui/Icon';
import { Modal, ConfirmModal } from '../components/ui/Modal';
import { Pagination } from '../components/ui/Pagination';
import { EmptyState, ErrorState, SkeletonRows } from '../components/ui/StateViews';
import { useToast } from '../components/ui/Toast';
import type { AdminUser, UserStatus } from '../types/api';
import {
  formatDate,
  formatDuration,
  formatNumber,
  formatRelativeTime,
  REQUEST_STATUS_LABEL,
  REQUEST_STATUS_TONE,
  USER_STATUS_LABEL,
} from '../utils/format';

const PAGE_SIZE = 7;

type StatusFilter = 'all' | UserStatus;

/** Кнопка с всплывающим меню действий строки. */
function RowActions({
  user,
  onEdit,
  onHistory,
  onToggleStatus,
}: {
  user: AdminUser;
  onEdit: (user: AdminUser) => void;
  onHistory: (user: AdminUser) => void;
  onToggleStatus: (user: AdminUser) => void;
}) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const buttonRef = useRef<HTMLButtonElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const [menuStyle, setMenuStyle] = useState<{ top: number; right: number } | null>(null);

  // Меню рендерится порталом в body с position: fixed — иначе его обрезает
  // прокручиваемый контейнер таблицы (.table-wrap { overflow-x: auto }).
  useLayoutEffect(() => {
    if (!open) {
      setMenuStyle(null);
      return;
    }
    const button = buttonRef.current;
    if (!button) return;
    const rect = button.getBoundingClientRect();
    const estimatedHeight = (menuRef.current?.offsetHeight ?? 140) + 8;
    const spaceBelow = window.innerHeight - rect.bottom;
    const top =
      spaceBelow < estimatedHeight ? Math.max(8, rect.top - estimatedHeight) : rect.bottom + 6;
    setMenuStyle({ top, right: Math.max(8, window.innerWidth - rect.right) });
  }, [open]);

  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event: MouseEvent) => {
      const target = event.target as Node;
      if (wrapRef.current?.contains(target) || menuRef.current?.contains(target)) return;
      setOpen(false);
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false);
    };
    const onScrollOrResize = () => setOpen(false);
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    window.addEventListener('resize', onScrollOrResize);
    document.addEventListener('scroll', onScrollOrResize, true);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
      window.removeEventListener('resize', onScrollOrResize);
      document.removeEventListener('scroll', onScrollOrResize, true);
    };
  }, [open]);

  return (
    <div className="row-menu-wrap" ref={wrapRef}>
      <button
        ref={buttonRef}
        type="button"
        className="btn btn-icon"
        aria-label={`Действия с пользователем ${user.name || `ID ${user.telegramId}`}`}
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        <Icon name="more" size={18} />
      </button>
      {open && menuStyle
        ? createPortal(
            <div
              ref={menuRef}
              className="menu-popover menu-popover-fixed"
              role="menu"
              style={{ top: menuStyle.top, right: menuStyle.right }}
            >
              <button
                type="button"
                className="menu-item"
                role="menuitem"
                onClick={() => {
                  setOpen(false);
                  onEdit(user);
                }}
              >
                Редактировать
              </button>
              <button
                type="button"
                className="menu-item"
                role="menuitem"
                onClick={() => {
                  setOpen(false);
                  onHistory(user);
                }}
              >
                История запросов
              </button>
              <button
                type="button"
                className={`menu-item${user.status === 'active' ? ' danger' : ''}`}
                role="menuitem"
                onClick={() => {
                  setOpen(false);
                  onToggleStatus(user);
                }}
              >
                {user.status === 'active' ? 'Заблокировать' : 'Разблокировать'}
              </button>
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}

interface UserFormModalProps {
  open: boolean;
  /** null — добавление нового пользователя, иначе — редактирование */
  user: AdminUser | null;
  onClose: () => void;
  onSaved: () => void;
}

function UserFormModal({ open, user, onClose, onSaved }: UserFormModalProps) {
  const { showToast } = useToast();
  const isEdit = user !== null;
  const [telegramId, setTelegramId] = useState('');
  const [name, setName] = useState('');
  const [username, setUsername] = useState('');
  const [errors, setErrors] = useState<{ telegramId?: string; submit?: string }>({});
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (open) {
      setTelegramId(user ? user.telegramId : '');
      setName(user ? user.name : '');
      setUsername(user ? user.username : '');
      setErrors({});
      setSubmitting(false);
    }
  }, [open, user]);

  const submit = async (event?: FormEvent) => {
    event?.preventDefault();
    const idValue = telegramId.trim();
    const nextErrors: { telegramId?: string } = {};
    if (!isEdit) {
      if (!idValue) nextErrors.telegramId = 'Укажите Telegram ID.';
      else if (!/^\d{5,15}$/.test(idValue)) nextErrors.telegramId = 'Telegram ID должен состоять из 5–15 цифр.';
    }
    setErrors(nextErrors);
    if (nextErrors.telegramId) return;

    setSubmitting(true);
    try {
      if (isEdit && user) {
        await usersService.update(user.id, {
          name: name.trim(),
          username: username.trim(),
        });
        showToast(`Пользователь ${name.trim() || `ID ${user.telegramId}`} сохранён.`, 'success');
      } else {
        await usersService.add({
          telegramId: idValue,
          name: name.trim() || undefined,
          username: username.trim() || undefined,
        });
        showToast(`Пользователь ${name.trim() || idValue} добавлен.`, 'success');
      }
      onSaved();
      onClose();
    } catch (error) {
      const message = errorMessage(error);
      setErrors({ submit: message });
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      open={open}
      title={isEdit ? 'Редактировать пользователя' : 'Добавить пользователя'}
      onClose={submitting ? () => undefined : onClose}
      closeOnOverlay={false}
      footer={
        <>
          <Button variant="ghost" onClick={onClose} disabled={submitting}>
            Отмена
          </Button>
          <Button variant="primary" onClick={() => void submit()} loading={submitting}>
            {isEdit ? 'Сохранить' : 'Добавить'}
          </Button>
        </>
      }
    >
      <form className="form-stack" onSubmit={(event) => void submit(event)}>
        <div className="field">
          <label className="field-label" htmlFor="user-form-telegram-id">
            Telegram ID
          </label>
          <input
            id="user-form-telegram-id"
            className={`input${errors.telegramId ? ' invalid' : ''}`}
            value={telegramId}
            onChange={(event) => setTelegramId(event.target.value)}
            placeholder="Например, 482910334"
            inputMode="numeric"
            autoComplete="off"
            disabled={isEdit}
            required={!isEdit}
          />
          {errors.telegramId ? (
            <div className="field-error">{errors.telegramId}</div>
          ) : (
            <div className="field-hint">
              {isEdit ? 'Telegram ID изменить нельзя.' : 'Числовой ID пользователя Telegram.'}
            </div>
          )}
        </div>
        <div className="field">
          <label className="field-label" htmlFor="user-form-name">
            Имя (необязательно)
          </label>
          <input
            id="user-form-name"
            className="input"
            value={name}
            onChange={(event) => setName(event.target.value)}
            placeholder="Например, Алексей Смирнов"
            autoComplete="off"
          />
        </div>
        <div className="field">
          <label className="field-label" htmlFor="user-form-username">
            Username (необязательно)
          </label>
          <input
            id="user-form-username"
            className="input"
            value={username}
            onChange={(event) => setUsername(event.target.value)}
            placeholder="@alex_s"
            autoComplete="off"
          />
        </div>
        {errors.submit ? <div className="field-error">{errors.submit}</div> : null}
        <button type="submit" style={{ display: 'none' }} aria-hidden tabIndex={-1} />
      </form>
    </Modal>
  );
}

function UserHistoryModal({ user, onClose }: { user: AdminUser; onClose: () => void }) {
  const requests = useAsync(
    (signal) => usersService.requests(user.id, signal),
    [user.id],
  );

  return (
    <Modal open title={`История запросов — ${user.name || `ID ${user.telegramId}`}`} onClose={onClose} wide>
      {requests.loading ? (
        <SkeletonRows rows={4} />
      ) : requests.error ? (
        <ErrorState message={requests.error} onRetry={requests.reload} compact />
      ) : requests.data && requests.data.items.length > 0 ? (
        <div className="user-requests-list">
          {requests.data.items.map((item) => (
            <div key={item.requestId} className="user-request-item">
              <div>
                <div className="user-request-message">{item.message}</div>
                <div className="user-request-meta">
                  #{item.requestId} · {formatDate(item.createdAt)} · {formatDuration(item.durationSec)}
                </div>
              </div>
              <Badge tone={REQUEST_STATUS_TONE[item.status]}>
                {REQUEST_STATUS_LABEL[item.status]}
              </Badge>
            </div>
          ))}
        </div>
      ) : (
        <EmptyState title="Запросов пока нет" compact />
      )}
    </Modal>
  );
}

export function UsersPage() {
  const { showToast } = useToast();
  const [searchInput, setSearchInput] = useState('');
  const search = useDebouncedValue(searchInput.trim(), 350);
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all');
  const [page, setPage] = useState(1);

  const [addOpen, setAddOpen] = useState(false);
  const [editUser, setEditUser] = useState<AdminUser | null>(null);
  const [historyUser, setHistoryUser] = useState<AdminUser | null>(null);
  const [statusTarget, setStatusTarget] = useState<AdminUser | null>(null);
  const [statusSaving, setStatusSaving] = useState(false);

  useEffect(() => {
    setPage(1);
  }, [search, statusFilter]);

  const users = useAsync(
    (signal) =>
      usersService.list(
        {
          search,
          status: statusFilter,
          page,
          pageSize: PAGE_SIZE,
        },
        signal,
      ),
    [search, statusFilter, page],
  );

  const data = users.data;

  const emptyReason = useMemo(() => {
    if (search || statusFilter !== 'all') {
      return {
        title: 'Пользователи не найдены',
        text: 'Попробуйте изменить поисковый запрос или фильтр по статусу.',
      };
    }
    return { title: 'Пользователей пока нет', text: 'Добавьте первого пользователя кнопкой «Добавить пользователя».' };
  }, [search, statusFilter]);

  const confirmToggleStatus = async () => {
    if (!statusTarget) return;
    const nextStatus: UserStatus = statusTarget.status === 'active' ? 'blocked' : 'active';
    setStatusSaving(true);
    try {
      await usersService.setStatus(statusTarget.id, nextStatus);
      showToast(
        nextStatus === 'blocked'
          ? `Пользователь ${statusTarget.name || `ID ${statusTarget.telegramId}`} заблокирован.`
          : `Пользователь ${statusTarget.name || `ID ${statusTarget.telegramId}`} разблокирован.`,
        'success',
      );
      setStatusTarget(null);
      users.reload();
    } catch (error) {
      showToast(errorMessage(error), 'error');
    } finally {
      setStatusSaving(false);
    }
  };

  return (
    <div className="page">
      <PageHeader
        title="Пользователи"
        subtitle="Управление доступом к Telegram-боту"
        actions={
          <Button
            variant="primary"
            icon={<Icon name="plus" size={16} />}
            onClick={() => setAddOpen(true)}
          >
            Добавить пользователя
          </Button>
        }
      />

      <div className="toolbar">
        <div className="input-wrap">
          <Icon name="search" size={16} />
          <input
            className="input"
            value={searchInput}
            onChange={(event) => setSearchInput(event.target.value)}
            placeholder="Поиск по ID, имени или username"
            aria-label="Поиск пользователей"
          />
        </div>
        <select
          className="select"
          value={statusFilter}
          onChange={(event) => setStatusFilter(event.target.value as StatusFilter)}
          aria-label="Фильтр по статусу"
        >
          <option value="all">Все статусы</option>
          <option value="active">Активен</option>
          <option value="blocked">Заблокирован</option>
        </select>
        <div className="spacer" />
      </div>

      <div className="list-summary">
        {data ? `Всего пользователей: ${formatNumber(data.total)}` : 'Загрузка списка пользователей…'}
      </div>

      <div className="card table-card">
        {users.loading ? (
          <SkeletonRows rows={PAGE_SIZE} />
        ) : users.error ? (
          <ErrorState message={users.error} onRetry={users.reload} />
        ) : data && data.items.length > 0 ? (
          <>
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th>Пользователь</th>
                    <th>Telegram ID</th>
                    <th>Статус</th>
                    <th>Запросы</th>
                    <th>Добавлен</th>
                    <th>Последняя активность</th>
                    <th aria-label="Действия" />
                  </tr>
                </thead>
                <tbody>
                  {data.items.map((user) => {
                    const displayName = user.name || `ID ${user.telegramId}`;
                    return (
                    <tr key={user.id}>
                      <td>
                        <div className="user-cell">
                          <Avatar name={displayName} />
                          <div>
                            <div className="user-name">{displayName}</div>
                            {user.username ? <div className="user-username">@{user.username}</div> : null}
                          </div>
                        </div>
                      </td>
                      <td className="table-mono">{user.telegramId}</td>
                      <td>
                        <Badge tone={user.status === 'active' ? 'green' : 'red'}>
                          {USER_STATUS_LABEL[user.status]}
                        </Badge>
                      </td>
                      <td className="table-mono">{formatNumber(user.requestsCount)}</td>
                      <td className="table-mono">{formatDate(user.addedAt)}</td>
                      <td>{formatRelativeTime(user.lastActivityAt)}</td>
                      <td>
                        <RowActions
                          user={user}
                          onEdit={(target) => setEditUser(target)}
                          onHistory={(target) => setHistoryUser(target)}
                          onToggleStatus={(target) => setStatusTarget(target)}
                        />
                      </td>
                    </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            <div className="table-footer">
              <div className="table-footer-info">
                Показано {data.items.length} из {formatNumber(data.total)} пользователей
              </div>
              <Pagination
                page={data.page}
                pageSize={data.pageSize}
                total={data.total}
                onChange={setPage}
              />
            </div>
          </>
        ) : (
          <EmptyState title={emptyReason.title} text={emptyReason.text} />
        )}
      </div>

      <UserFormModal
        open={addOpen || editUser !== null}
        user={editUser}
        onClose={() => {
          setAddOpen(false);
          setEditUser(null);
        }}
        onSaved={() => {
          if (!editUser) setPage(1);
          users.reload();
        }}
      />

      {historyUser ? (
        <UserHistoryModal user={historyUser} onClose={() => setHistoryUser(null)} />
      ) : null}

      <ConfirmModal
        open={statusTarget !== null}
        title={statusTarget?.status === 'active' ? 'Заблокировать пользователя?' : 'Разблокировать пользователя?'}
        text={
          statusTarget?.status === 'active'
            ? `Пользователь ${statusTarget?.name || `ID ${statusTarget?.telegramId}`} потеряет доступ к Telegram-боту. Его история запросов сохранится.`
            : `Пользователь ${statusTarget?.name || `ID ${statusTarget?.telegramId}`} снова сможет обращаться к Telegram-боту.`
        }
        confirmLabel={statusTarget?.status === 'active' ? 'Заблокировать' : 'Разблокировать'}
        danger={statusTarget?.status === 'active'}
        loading={statusSaving}
        onConfirm={() => void confirmToggleStatus()}
        onCancel={() => {
          if (!statusSaving) setStatusTarget(null);
        }}
      />
    </div>
  );
}
