import React, { useEffect, useId, useRef, useState } from 'react';
import {
  NOTIFICATION_RETENTION_HINT,
  formatNotificationRelativeTime,
  getNotificationClearActionCopy,
  isNotificationActive,
  isPlainTextNotification,
  type NotificationItem,
} from '../lib/notificationCenter';
import { CountBadge } from './CountBadge';
import { HyperGlassIcon } from './HyperGlassIcon';
import { SrOnly } from './SrOnly';
import { useNotificationCenter } from './NotificationCenterProvider';
import { ProgressBar } from './ProgressBar';
import { useModalKeyboardFocus } from './useModalKeyboardFocus';

const STATUS_BADGE_MAP: Partial<
  Record<NotificationItem['status'], { label: string; pillClass: string }>
> = {
  queued: { label: '排队中', pillClass: 'hg-pill-system' },
  running: { label: '进行中', pillClass: 'hg-pill-system' },
  succeeded: { label: '已完成', pillClass: 'hg-pill-ok' },
  failed: { label: '已失败', pillClass: 'hg-pill-danger' },
  interrupted: { label: '重启中断', pillClass: 'hg-pill-warn' },
};

export interface NotificationBellProps {
  className?: string;
  onOpenUpdateCenter?: (batchId?: string) => void;
  onOpenSettings?: () => void;
}

export const NotificationBell: React.FC<NotificationBellProps> = ({
  className = '',
  onOpenUpdateCenter,
  onOpenSettings,
}) => {
  const {
    notifications,
    summary,
    panelOpen,
    setPanelOpen,
    refresh,
    dismiss,
    clearFinished,
    cancelHubDownload,
    cancelHubBatchUpdate,
  } = useNotificationCenter();
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const panelRef = useRef<HTMLDivElement | null>(null);
  const baseId = useId();
  const panelId = `hg-notification-panel-${baseId}`;
  const [confirmCancelId, setConfirmCancelId] = useState<string | null>(null);
  const [cancellingId, setCancellingId] = useState<string | null>(null);
  const [clearingAll, setClearingAll] = useState<boolean>(false);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  useEffect(() => {
    if (!panelOpen) {
      return;
    }
    setNowMs(Date.now());
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 30_000);
    return () => {
      window.clearInterval(timer);
    };
  }, [panelOpen]);

  useModalKeyboardFocus({
    layerId: 'notification-center-popover',
    layerKind: 'popover',
    isOpen: panelOpen,
    dialogRef: panelRef,
    triggerRef,
    onCancel: () => setPanelOpen(false),
  });

  useEffect(() => {
    if (!panelOpen) {
      setConfirmCancelId(null);
      return;
    }
    const ownerDoc = wrapRef.current?.ownerDocument ?? document;
    const handlePointerDown = (event: PointerEvent) => {
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      if (
        wrapRef.current &&
        !path.includes(wrapRef.current) &&
        !wrapRef.current.contains(event.target as Node)
      ) {
        setPanelOpen(false);
      }
    };
    ownerDoc.addEventListener('pointerdown', handlePointerDown, true);
    return () => {
      ownerDoc.removeEventListener('pointerdown', handlePointerDown, true);
    };
  }, [panelOpen, setPanelOpen]);

  const handleToggle = () => {
    setPanelOpen((prev) => {
      const next = !prev;
      if (next) {
        void refresh();
      }
      return next;
    });
  };
  const clearAction = getNotificationClearActionCopy(summary);

  return (
    <div
      className={`hg-topbar-menu-wrap hg-notif-wrap${className ? ` ${className}` : ''}`}
      ref={wrapRef}
    >
      <button
        ref={triggerRef}
        type="button"
        className={`hg-btn hg-btn-glass hg-btn-topbar-compact hg-notif-bell-btn${
          summary.activeCount > 0 ? ' is-active' : ''
        }`}
        aria-haspopup="dialog"
        aria-expanded={panelOpen}
        aria-controls={panelOpen ? panelId : undefined}
        data-testid="hg-notification-bell-btn"
        onClick={handleToggle}
      >
        {summary.activeCount > 0 ? (
          <span className="hg-notif-active-fx" aria-hidden="true">
            <span className="hg-notif-active-glow">
              <span className="hg-notif-active-glow-ring" />
            </span>
            <span className="hg-notif-active-ring" />
          </span>
        ) : null}
        <HyperGlassIcon name="bell" size={18} />
        <SrOnly>
          {summary.totalCount > 0 ? `通知中心（${summary.totalCount} 条通知）` : '通知中心'}
        </SrOnly>
        <CountBadge
          text={summary.totalCount > 0 ? summary.badgeText : ''}
          tone={summary.badgeTone}
          testId="hg-notification-badge"
        />
      </button>

      {panelOpen ? (
        <div
          ref={panelRef}
          id={panelId}
          className="hg-notif-popover"
          role="dialog"
          aria-label="通知中心"
          tabIndex={-1}
          data-testid="hg-notification-panel"
        >
          <div className="hg-notif-popover-head">
            <div className="hg-notif-popover-title-wrap">
              <strong className="hg-notif-popover-title">通知中心</strong>
              {summary.totalCount > 0 ? (
                <span className="hg-notif-popover-count hg-tabular-nums">
                  {summary.activeCount > 0
                    ? `${summary.activeCount} 项进行中`
                    : `${summary.totalCount} 条`}
                </span>
              ) : null}
            </div>

            <div className="hg-notif-head-actions">
              {onOpenSettings ? (
                <button
                  type="button"
                  className="hg-btn hg-btn-glass hg-btn-sm"
                  data-testid="hg-notification-settings-btn"
                  onClick={() => {
                    setPanelOpen(false);
                    onOpenSettings();
                  }}
                >
                  <HyperGlassIcon name="settings-gear" size={14} />
                  <span>通知设置</span>
                </button>
              ) : null}

              {summary.hasClearable ? (
                <button
                  type="button"
                  className="hg-btn hg-btn-glass hg-btn-sm"
                  disabled={clearingAll}
                  title={clearAction.title}
                  aria-label={clearAction.ariaLabel}
                  data-testid="hg-notification-clear-all-btn"
                  onClick={async () => {
                    setClearingAll(true);
                    try {
                      await clearFinished();
                    } finally {
                      setClearingAll(false);
                    }
                  }}
                >
                  {clearAction.label}
                </button>
              ) : null}
            </div>
          </div>

          <div className="hg-notif-list">
            {notifications.length === 0 ? (
              <div className="hg-notif-empty" data-testid="hg-notification-empty">
                暂无通知
              </div>
            ) : (
              notifications.map((item) => {
                const active = isNotificationActive(item);
                const isNotice = isPlainTextNotification(item);
                const badge = STATUS_BADGE_MAP[item.status];
                const isDeterminate =
                  !isNotice && item.progressMode === 'determinate' && item.percent !== null;
                const canCancelDownload =
                  active &&
                  item.actionKind === 'hub_cancel_download' &&
                  Boolean(item.actionTarget);
                const canCancelBatch =
                  active &&
                  item.actionKind === 'hub_cancel_batch_update' &&
                  Boolean(item.actionTarget);
                const canCancelAction = canCancelDownload || canCancelBatch;
                const canOpenUpdateCenter =
                  !active &&
                  item.actionKind === 'hub_open_update_center' &&
                  Boolean(item.actionTarget) &&
                  Boolean(onOpenUpdateCenter);
                const relTime = formatNotificationRelativeTime(item, nowMs);
                const isConfirmingCancel =
                  canCancelAction && confirmCancelId === item.id;
                const isCancellingThis = cancellingId === item.id;

                return (
                  <div
                    key={item.id}
                    className={`hg-op-progress-card hg-notif-item is-${item.status}`}
                    data-testid={item.testId || `notification-item-${item.id}`}
                    data-notification-id={item.id}
                    data-notification-kind={isNotice ? 'notice' : 'task'}
                    data-operation-status={isNotice ? undefined : item.status}
                  >
                    <div className="hg-op-progress-head">
                      <div className="hg-op-progress-title-row">
                        {active ? (
                          <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
                        ) : isNotice ? (
                          <HyperGlassIcon name="info-circle" size={15} />
                        ) : item.status === 'succeeded' ? (
                          <HyperGlassIcon name="check-circle" size={15} />
                        ) : (
                          <HyperGlassIcon name="alert-triangle" size={15} />
                        )}
                        <strong className="hg-op-progress-title">{item.title}</strong>
                      </div>

                      <div className="hg-notif-item-badges">
                        <span className="hg-notif-owner-chip">{item.ownerLabel}</span>
                        {badge ? (
                          <span className={`hg-dm-status-pill ${badge.pillClass}`}>
                            {badge.label}
                          </span>
                        ) : null}
                      </div>
                    </div>

                    <div className="hg-notif-item-meta-row hg-tabular-nums">
                      <div className="hg-op-progress-meta">
                        {item.stage ? (
                          <span className="hg-op-progress-stage">{item.stage}</span>
                        ) : null}
                        {isDeterminate && item.percent !== null ? (
                          <strong className="hg-op-progress-pct">
                            {item.percent.toFixed(0)}%
                          </strong>
                        ) : null}
                        {relTime ? (
                          <time
                            className="hg-notif-item-time"
                            dateTime={relTime.dateTime}
                            title={relTime.title}
                            data-testid={`hg-notification-time-${item.id}`}
                          >
                            {relTime.label}
                          </time>
                        ) : null}
                      </div>

                      <div className="hg-notif-item-actions">
                        {canCancelAction && !isConfirmingCancel ? (
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm hg-btn-glass"
                            disabled={isCancellingThis}
                            data-testid={`hg-notification-cancel-btn-${item.id}`}
                            onClick={() => setConfirmCancelId(item.id)}
                          >
                            {canCancelBatch ? '取消剩余' : '取消'}
                          </button>
                        ) : null}
                        {canOpenUpdateCenter ? (
                          <button
                            type="button"
                            className="hg-btn hg-btn-primary hg-btn-sm"
                            data-testid={`hg-notification-open-update-center-${item.id}`}
                            onClick={() => {
                              setPanelOpen(false);
                              onOpenUpdateCenter?.(item.actionTarget ?? undefined);
                            }}
                          >
                            前往重试
                          </button>
                        ) : null}
                        {!active ? (
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            aria-label={`清除 ${item.title}`}
                            data-testid={`hg-notification-dismiss-${item.id}`}
                            onClick={() => void dismiss(item.id)}
                          >
                            清除
                          </button>
                        ) : null}
                      </div>
                    </div>

                    {isDeterminate && item.percent !== null ? (
                      <ProgressBar
                        ariaLabel={item.title}
                        model={{
                          kind: 'task',
                          fillPercent: Math.max(0, Math.min(100, item.percent)),
                          tone:
                            item.status === 'failed'
                              ? 'danger'
                              : item.status === 'succeeded'
                                ? 'ok'
                                : 'primary',
                          valueLabel: `${item.percent.toFixed(0)}%`,
                          statusLabel: null,
                          captionLabel: null,
                        }}
                      />
                    ) : active ? (
                      <div
                        className="hg-op-indeterminate-track"
                        role="progressbar"
                        aria-label={item.title}
                        aria-valuetext={item.stage || item.detail || '执行中'}
                      >
                        <div className="hg-op-indeterminate-bar" />
                      </div>
                    ) : null}

                    {item.detail || item.error ? (
                      <div className="hg-op-progress-detail hg-tabular-nums">
                        {item.status === 'failed' || item.status === 'interrupted'
                          ? item.error || item.detail
                          : item.detail}
                      </div>
                    ) : null}

                    {isConfirmingCancel && item.actionTarget ? (
                      <div className="hg-notif-cancel-confirm">
                        <span>
                          {canCancelBatch
                            ? '确认取消剩余的批量更新吗？已进入安装阶段的插件会安全完成，未开始的任务将被取消。'
                            : '确认取消下载？临时文件将被删除。'}
                        </span>
                        <div className="hg-notif-cancel-actions">
                          <button
                            type="button"
                            className="hg-btn hg-btn-glass hg-btn-sm"
                            disabled={isCancellingThis}
                            onClick={() => setConfirmCancelId(null)}
                          >
                            {canCancelBatch ? '继续更新' : '继续下载'}
                          </button>
                          <button
                            type="button"
                            className="hg-btn hg-btn-danger hg-btn-sm"
                            disabled={isCancellingThis}
                            onClick={async () => {
                              setCancellingId(item.id);
                              try {
                                if (canCancelBatch) {
                                  await cancelHubBatchUpdate();
                                } else {
                                  await cancelHubDownload(item.actionTarget!);
                                }
                              } finally {
                                setCancellingId(null);
                                setConfirmCancelId(null);
                              }
                            }}
                          >
                            {isCancellingThis ? '正在取消' : '确认取消'}
                          </button>
                        </div>
                      </div>
                    ) : null}

                    {item.linkAction ? (
                      <div className="hg-notif-link-row">
                        <a
                          className="hg-btn hg-btn-glass hg-btn-sm"
                          href={item.linkAction.href}
                          download={item.linkAction.download}
                        >
                          {item.linkAction.label}
                        </a>
                      </div>
                    ) : null}
                  </div>
                );
              })
            )}
          </div>

          <div className="hg-notif-popover-foot" data-testid="hg-notification-retention-note">
            {NOTIFICATION_RETENTION_HINT}
          </div>
        </div>
      ) : null}
    </div>
  );
};
