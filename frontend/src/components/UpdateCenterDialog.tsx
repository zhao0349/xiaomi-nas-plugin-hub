import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { focusIfLost, useModalKeyboardFocus } from './useModalKeyboardFocus';
import { useMenuKeyboard } from '../lib/useMenuKeyboard';
import marketIcon from '../../../assets/icons/hub-store.svg?inline';
import {
  autoUpdateHistoryStatusMeta,
  formatAutoUpdateTimestamp,
  formatVersionTransition,
  type AutoUpdateConfig,
} from '../lib/autoUpdateState';
import {
  collectRetryableBatchTargets,
  computeBatchOverallPercent,
  defaultSelectedTargets,
  formatIgnoreRuleLabel,
  formatUpdateSummaryText,
  isBatchActive,
  partitionUpdateItems,
  resolveFocusedBatchStatus,
  type BatchItemStatus,
  type FocusedBatchVerificationState,
  type UnifiedUpdateEntry,
  type UpdateCenterSnapshot,
  type UpdateIgnoreMode,
} from '../lib/updateCenterState';
import { HyperGlassCheckbox } from './HyperGlassCheckbox';
import { HyperGlassIcon } from './HyperGlassIcon';
import { HyperGlassModal } from './HyperGlassModal';
import { ProgressBar } from './ProgressBar';
import {
  SegmentedControl,
  segmentedPanelId,
  segmentedTabId,
} from './SegmentedControl';

interface Props {
  snapshot: UpdateCenterSnapshot | null;
  checkingAll: boolean;
  checkingTargetKey: string | null;
  ignoringTargetKey: string | null;
  batchBusy: boolean;
  reconnectingHub: boolean;
  focusedBatchId?: string | null;
  focusedBatchState?: FocusedBatchVerificationState;
  onRetryVerifyFocusedBatch?: () => void;
  onClearFocusedBatch?: () => void;
  coveredByNestedModal?: boolean;
  iconUrl: (relPath: string) => string;
  onCheckAll: () => Promise<void>;
  onCheckSingle: (entry: UnifiedUpdateEntry, triggerElementId: string) => Promise<void>;
  onSetIgnore: (targetKey: string, mode: UpdateIgnoreMode, version?: string) => Promise<void>;
  onStartBatch: (targets: string[]) => Promise<void>;
  onCancelBatch: () => Promise<void>;
  onUpdateAutoConfig: (patch: Partial<AutoUpdateConfig>) => Promise<void>;
  autoSaving: boolean;
  autoError: string;
  onClose: () => void;
}

const BATCH_STATUS_LABELS: Record<BatchItemStatus, string> = {
  queued: '排队中',
  running: '更新中',
  waiting_restart: '等待重启',
  succeeded: '已完成',
  failed: '失败',
  skipped: '已跳过',
  cancelled: '已取消',
  interrupted: '已中断',
};

const HUB_UPGRADE_GUIDANCE_TEXT = '需先更新 Hub 或与 Hub 一并勾选批量更新';

export function triggerRowUpdate(
  entry: UnifiedUpdateEntry,
  onTrigger: (targets: string[]) => void,
): boolean {
  if (entry.kind === 'plugin' && entry.item.requiresHubUpgrade) {
    return false;
  }
  onTrigger([entry.item.targetKey]);
  return true;
}

function UpdateRowMenu({ focusedRow, children }: {
  focusedRow: React.RefObject<HTMLDivElement | null>;
  children: (menu: ReturnType<typeof useMenuKeyboard>, open: boolean) => ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const wrap = useRef<HTMLDivElement | null>(null);
  const menu = useMenuKeyboard(open, setOpen, wrap);
  return <div className="hg-card-menu-wrap" ref={wrap}
    onFocus={event => { focusedRow.current = event.currentTarget; }}
    onBlur={event => {
      if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget as Node)) focusedRow.current = null;
      menu.onBlur(event);
    }}>{children(menu, open)}</div>;
}

export function UpdateCenterDialog({
  snapshot,
  checkingAll,
  checkingTargetKey,
  ignoringTargetKey,
  batchBusy,
  reconnectingHub,
  focusedBatchId = null,
  focusedBatchState = 'idle',
  onRetryVerifyFocusedBatch,
  onClearFocusedBatch,
  coveredByNestedModal = false,
  iconUrl,
  onCheckAll,
  onCheckSingle,
  onSetIgnore,
  onStartBatch,
  onCancelBatch,
  onUpdateAutoConfig,
  autoSaving,
  autoError,
  onClose,
}: Props) {
  const [activeTab, setActiveTab] = useState<string>('updates');
  const [selectedKeys, setSelectedKeys] = useState<Set<string>>(() => new Set());
  const knownEligibleKeysRef = useRef<Set<string>>(new Set());
  const [confirmHubBatch, setConfirmHubBatch] = useState<string[] | null>(null);
  const [ignoredOpen, setIgnoredOpen] = useState(true);
  const [upToDateOpen, setUpToDateOpen] = useState(false);

  const focusedRow = useRef<HTMLDivElement | null>(null);
  const checkAllButton = useRef<HTMLButtonElement | null>(null);
  const confirmDialogRef = useRef<HTMLDivElement | null>(null);
  const confirmTriggerRef = useRef<HTMLElement | null>(null);
  const confirmDescId = `hg-uc-hub-confirm-desc-${useId()}`;

  const { restoreTriggerFocus: restoreConfirmTriggerFocus } = useModalKeyboardFocus({
    layerId: 'update-center-hub-confirm',
    layerKind: 'alertdialog',
    isOpen: Boolean(confirmHubBatch),
    dialogRef: confirmDialogRef,
    triggerRef: confirmTriggerRef,
    disabled: batchBusy || reconnectingHub,
    onCancel: () => setConfirmHubBatch(null),
  });

  useLayoutEffect(() => {
    const previous = focusedRow.current;
    const fallback = checkAllButton.current;
    if (!previous || previous.isConnected || !fallback) return;
    focusedRow.current = null;
    // A result can move the row into a collapsed section. Don't take focus
    // back if the user moved elsewhere or a nested confirmation is open.
    if (coveredByNestedModal) return;
    const dialog = fallback.closest<HTMLElement>('[role="dialog"]');
    focusIfLost(fallback.disabled ? dialog : fallback);
  });

  const { pendingUpdates, ignoredItems, upToDateItems } = useMemo(
    () => partitionUpdateItems(snapshot),
    [snapshot],
  );
  const eligiblePending = useMemo(
    () => pendingUpdates.filter((e) => e.item.eligible),
    [pendingUpdates],
  );
  const eligibleKeys = useMemo(
    () => eligiblePending.map((e) => e.item.targetKey),
    [eligiblePending],
  );
  const eligibleKeysSig = eligibleKeys.join('\0');

  useEffect(() => {
    if (!snapshot) {
      return;
    }
    const currentEligible = eligibleKeysSig ? eligibleKeysSig.split('\0') : [];
    const valid = new Set(currentEligible);
    const prevKnown = knownEligibleKeysRef.current;
    const newlyDiscovered = currentEligible.filter((k) => !prevKnown.has(k));
    knownEligibleKeysRef.current = valid;
    const defaultNew = new Set(
      defaultSelectedTargets(
        pendingUpdates.filter((e) => newlyDiscovered.includes(e.item.targetKey)),
      ),
    );
    setSelectedKeys((prev) => {
      const next = new Set<string>();
      for (const k of prev) {
        if (valid.has(k)) {
          next.add(k);
        }
      }
      for (const k of defaultNew) {
        next.add(k);
      }
      return next;
    });
  }, [eligibleKeysSig, pendingUpdates, snapshot]);


  const batch = snapshot?.batch ?? null;
  const activeBatch = isBatchActive(batch);
  const focusedBatchStatus = useMemo(
    () => resolveFocusedBatchStatus(snapshot, focusedBatchId, focusedBatchState),
    [snapshot, focusedBatchId, focusedBatchState],
  );
  const isFocusedBatchVerifying = focusedBatchStatus === 'checking';
  const isFocusedBatchUnverified = focusedBatchStatus === 'unverified';
  const isFocusedBatchStale = focusedBatchStatus === 'stale';
  const retryableTargets = useMemo(() => {
    if (isFocusedBatchVerifying || isFocusedBatchUnverified || isFocusedBatchStale) {
      return [];
    }
    return collectRetryableBatchTargets(snapshot, focusedBatchId);
  }, [snapshot, focusedBatchId, isFocusedBatchVerifying, isFocusedBatchUnverified, isFocusedBatchStale]);
  const selectedTargets = eligibleKeys.filter((k) => selectedKeys.has(k));
  const allSelected = eligibleKeys.length > 0 && selectedTargets.length === eligibleKeys.length;
  const someSelected = selectedTargets.length > 0 && !allSelected;
  const checkDisabled = checkingAll || Boolean(snapshot?.checking) || activeBatch || batchBusy || reconnectingHub;

  const autoState = snapshot?.auto ?? null;
  const autoConfig: AutoUpdateConfig = autoState?.config ?? {
    autoUpdateHub: false,
    autoUpdatePlugins: false,
    includeThirdPartySources: false,
  };
  const autoDisabled = autoSaving || !autoState;

  const triggerBatch = (targets: string[]) => {
    if (targets.length === 0 || activeBatch || batchBusy || reconnectingHub) {
      return;
    }
    if (targets.includes('hub')) {
      const root = checkAllButton.current?.getRootNode?.() as (Document | ShadowRoot) | undefined;
      confirmTriggerRef.current =
        ((root && 'activeElement' in root ? root.activeElement : null) ??
          (typeof document !== 'undefined' ? document.activeElement : null)) as HTMLElement | null;
      setConfirmHubBatch(targets);
      return;
    }
    void onStartBatch(targets);
  };

  const toggleAll = (checked: boolean) => {
    setSelectedKeys(checked ? new Set(eligibleKeys) : new Set());
  };

  const toggleOne = (key: string, checked: boolean) => {
    setSelectedKeys((prev) => {
      const next = new Set(prev);
      if (checked) {
        next.add(key);
      } else {
        next.delete(key);
      }
      return next;
    });
  };

  const renderEntryIcon = (entry: UnifiedUpdateEntry) => {
    if (entry.kind === 'hub') {
      return <img className="hg-uc-icon" src={marketIcon} width={34} height={34} alt="" />;
    }
    const url = entry.item.icon ? iconUrl(entry.item.icon) : '';
    if (!url) {
      return (
        <span className="hg-uc-icon-fallback" aria-hidden="true">
          <HyperGlassIcon name="hub-prism" size={18} />
        </span>
      );
    }
    return <img className="hg-uc-icon" src={url} width={34} height={34} alt="" referrerPolicy="no-referrer" />;
  };

  const renderSourcePill = (entry: UnifiedUpdateEntry) => {
    if (entry.kind === 'hub') {
      return <span className="hg-uc-pill is-official">Hub 本体</span>;
    }
    const isOfficial = entry.item.sourceId === 'official';
    if (entry.item.sourceId === 'manual') {
      return <span className="hg-uc-pill">手动安装</span>;
    }
    return (
      <span className={`hg-uc-pill ${isOfficial ? 'is-official' : 'is-third'}`}>
        {entry.item.sourceName}
      </span>
    );
  };

  const renderRowMenu = (entry: UnifiedUpdateEntry, section: 'pending' | 'ignored' | 'uptodate') => {
    const key = entry.item.targetKey;
    const rowLocked = activeBatch || batchBusy || reconnectingHub;
    const rowBusy = checkingTargetKey === key || ignoringTargetKey === key || rowLocked;
    const menuBtnId = `hg-uc-menu-btn-${key}`;
    const targetVer =
      entry.kind === 'hub'
        ? entry.item.latestVersion
        : entry.item.latestVersion;

    return (
      <UpdateRowMenu focusedRow={focusedRow}>
        {(menu, isOpen) => <>
        <button
          id={menuBtnId}
          type="button"
          className="hg-btn hg-btn-glass hg-btn-sm"
          aria-haspopup="menu"
          aria-expanded={isOpen}
          aria-label={`${entry.item.name} 更多操作`}
          data-testid={`hg-uc-menu-btn-${key}`}
          disabled={rowLocked}
          aria-disabled={rowBusy || undefined}
          onClick={() => { if (!rowBusy) menu.toggle(); }}
          onKeyDown={event => { if (!rowBusy) menu.onTriggerKeyDown(event); }}
          aria-controls={isOpen ? menuBtnId + '-menu' : undefined}
        >
          {checkingTargetKey === key || ignoringTargetKey === key ? (
            <HyperGlassIcon name="spinner" size={14} className="hg-spin" />
          ) : (
            <HyperGlassIcon name="more-horizontal" size={16} />
          )}
        </button>

        {isOpen && (
          <div className="hg-card-menu-popover" role="menu" id={menuBtnId + '-menu'} onKeyDown={menu.onMenuKeyDown} aria-label={`${entry.item.name} 操作`}>
            {entry.item.canCheck && (
              <button
                type="button"
                role="menuitem" tabIndex={-1}
                className="hg-card-menu-item"
                disabled={rowBusy}
                onClick={() => {
                  menu.close();
                  void onCheckSingle(entry, menuBtnId);
                }}
              >
                <HyperGlassIcon name="refresh" size={14} />
                <span>检查更新</span>
              </button>
            )}
            {section === 'ignored' ? (
              <button
                type="button"
                role="menuitem" tabIndex={-1}
                className="hg-card-menu-item"
                disabled={rowBusy}
                onClick={() => {
                  menu.close();
                  void onSetIgnore(key, 'none');
                }}
              >
                <HyperGlassIcon name="check-circle" size={14} />
                <span>取消忽略更新</span>
              </button>
            ) : (
              <>
                {section === 'pending' && targetVer && (
                  <button
                    type="button"
                    role="menuitem" tabIndex={-1}
                    className="hg-card-menu-item"
                    disabled={rowBusy}
                    onClick={() => {
                      menu.close();
                      void onSetIgnore(key, 'version', targetVer);
                    }}
                  >
                    <HyperGlassIcon name="eye-off" size={14} />
                    <span>忽略此版本</span>
                  </button>
                )}
                <button
                  type="button"
                  role="menuitem" tabIndex={-1}
                  className="hg-card-menu-item"
                  disabled={rowBusy}
                  onClick={() => {
                    menu.close();
                    void onSetIgnore(key, 'all');
                  }}
                >
                  <HyperGlassIcon name="eye-off" size={14} />
                  <span>永久忽略更新</span>
                </button>
              </>
            )}
          </div>
        )}
        </>}
      </UpdateRowMenu>
    );
  };

  const batchProgress = batch ? computeBatchOverallPercent(batch) : null;
  const batchFailureErrors =
    batch && batch.status === 'failed'
      ? batch.items
          .filter(
            (item) =>
              (item.status === 'failed' || item.status === 'interrupted') &&
              Boolean(item.error),
          )
          .map((item) => `${item.name}：${item.error}`)
      : [];
  const batchFailureAlertText =
    batch && batch.status === 'failed' && batchProgress
      ? batchFailureErrors.length > 0
        ? `批量更新未全部完成（${batchProgress.doneCount}/${batchProgress.totalCount}）：${batchFailureErrors.join('；')}`
        : `批量更新未全部完成（${batchProgress.doneCount}/${batchProgress.totalCount}）`
      : '';
  const hubConfirmVersion = snapshot?.hub.latestVersion || '';
  const confirmRemainingCount = confirmHubBatch
    ? confirmHubBatch.filter((k) => k !== 'hub').length
    : 0;

  return (
    <HyperGlassModal
      isOpen
      modalId="update-center"
      triggerElementId="updateCenterBtn"
      coveredByNestedModal={coveredByNestedModal}
      closeButtonAutoFocus
      size="wide"
      ariaLabel="更新中心"
      closeAriaLabel="关闭更新中心"
      onClose={onClose}
      title="更新中心"
    >
      <div className="hg-uc-header-bar" data-testid="hg-update-center-header">
        <div className="hg-uc-header-copy">
          <div className="hg-uc-header-title" role="status">
            {reconnectingHub ? '正在等待 Hub 重启并重新连接…' : formatUpdateSummaryText(snapshot)}
          </div>
          <div className="hg-uc-header-meta tabular-nums">
            上次检查：{formatAutoUpdateTimestamp(snapshot?.lastCheckedAt)}
          </div>
          {snapshot?.sourceError && (
            <div className="hg-uc-header-error">{snapshot.sourceError}</div>
          )}
          {snapshot?.hub.error && !snapshot.hub.ignored && (
            <div className="hg-uc-header-error">Hub 检查：{snapshot.hub.error}</div>
          )}
        </div>

        <div className="hg-uc-header-actions">
          <button
            type="button"
            className="hg-btn hg-btn-glass"
            ref={checkAllButton}
            data-testid="hg-uc-check-all-btn"
            disabled={checkDisabled}
            onClick={() => void onCheckAll()}
          >
            <HyperGlassIcon
              name={checkingAll || snapshot?.checking ? 'spinner' : 'refresh'}
              size={15}
              className={checkingAll || snapshot?.checking ? 'hg-spin' : undefined}
            />
            <span>{checkingAll || snapshot?.checking ? '检查中…' : '检查更新'}</span>
          </button>

          {activeBatch ? (
            <button
              type="button"
              className="hg-btn hg-btn-danger"
              data-testid="hg-uc-cancel-batch-btn"
              disabled={batchBusy || Boolean(batch?.cancelRequested) || reconnectingHub}
              onClick={() => void onCancelBatch()}
            >
              <span>{batch?.cancelRequested ? '正在取消…' : '取消剩余更新'}</span>
            </button>
          ) : (
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              data-testid="hg-uc-batch-start-btn"
              disabled={selectedTargets.length === 0 || batchBusy || reconnectingHub}
              onClick={() => triggerBatch(selectedTargets)}
            >
              <HyperGlassIcon name={batchBusy ? 'spinner' : 'upgrade-arrow'} size={15} className={batchBusy ? 'hg-spin' : undefined} />
              <span>
                {allSelected && eligibleKeys.length > 1
                  ? '一键更新全部'
                  : selectedTargets.length > 0
                    ? `更新所选（${selectedTargets.length}）`
                    : '一键更新全部'}
              </span>
            </button>
          )}
        </div>
      </div>

      {confirmHubBatch && (
        <div
          ref={confirmDialogRef}
          className="hg-uc-confirm-card"
          role="alertdialog"
          aria-label="确认包含 Hub 的批量更新"
          aria-describedby={confirmDescId}
          tabIndex={-1}
          data-testid="hg-uc-hub-confirm"
        >
          <div id={confirmDescId}>
            本次更新包含 Hub 本体（{snapshot?.hub.currentVersion} → {hubConfirmVersion}）。升级期间管理面板会短暂断开重连
            {confirmRemainingCount > 0
              ? `，重启后系统将在后台自动继续更新其余 ${confirmRemainingCount} 款插件（关闭页面也不会中断）。`
              : '，完成后会自动恢复连接。'}
            确认开始吗？
          </div>
          <div className="hg-uc-confirm-actions">
            <button
              type="button"
              className="hg-btn hg-btn-glass hg-btn-sm"
              onClick={() => {
                setConfirmHubBatch(null);
                restoreConfirmTriggerFocus();
              }}
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary hg-btn-sm"
              data-testid="hg-uc-hub-confirm-submit"
              disabled={batchBusy || reconnectingHub || activeBatch}
              onClick={() => {
                const targets = confirmHubBatch;
                setConfirmHubBatch(null);
                void onStartBatch(targets);
              }}
            >
              确认开始
            </button>
          </div>
        </div>
      )}

      {isFocusedBatchVerifying ? (
        <div
          className="hg-uc-batch-banner"
          role="status"
          data-testid="hg-uc-focus-batch-checking"
        >
          <div className="hg-uc-batch-head">
            <span className="hg-uc-batch-head-left">
              <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
              <span>正在核对通知对应的更新批次状态…</span>
            </span>
          </div>
        </div>
      ) : isFocusedBatchUnverified ? (
        <div
          className="hg-uc-stale-batch-card"
          role="status"
          data-testid="hg-uc-unverified-batch-notice"
        >
          <div className="hg-uc-stale-batch-head">
            <HyperGlassIcon name="alert-triangle" size={15} />
            <span>无法核对通知对应的批量更新状态</span>
          </div>
          <div>
            当前无法读取最新更新状态，为避免误操作过期批次，已禁用从此通知直接重试。请重新读取状态，或转到当前更新中心查看。
          </div>
          {(onRetryVerifyFocusedBatch || onClearFocusedBatch) && (
            <div className="hg-uc-stale-batch-actions">
              {onRetryVerifyFocusedBatch && (
                <button
                  type="button"
                  className="hg-btn hg-btn-primary hg-btn-sm"
                  data-testid="hg-uc-retry-verify-batch-btn"
                  onClick={onRetryVerifyFocusedBatch}
                >
                  重新读取
                </button>
              )}
              {onClearFocusedBatch && (
                <button
                  type="button"
                  className="hg-btn hg-btn-glass hg-btn-sm"
                  data-testid="hg-uc-view-current-update-center-btn"
                  onClick={onClearFocusedBatch}
                >
                  转到当前更新中心
                </button>
              )}
            </div>
          )}
        </div>
      ) : isFocusedBatchStale ? (
        <div
          className="hg-uc-stale-batch-card"
          role="status"
          data-testid="hg-uc-stale-batch-notice"
        >
          <div className="hg-uc-stale-batch-head">
            <HyperGlassIcon name="alert-triangle" size={15} />
            <span>该通知对应的批量更新已过期</span>
          </div>
          <div>
            {batch
              ? '当前更新中心已记录更新的批量任务，为避免误操作其他批次，无法直接从此通知重试原批次失败项。'
              : '原批量更新记录已不存在，无法直接从此通知重试原批次失败项。'}
          </div>
          {onClearFocusedBatch && (
            <div className="hg-uc-stale-batch-actions">
              <button
                type="button"
                className="hg-btn hg-btn-glass hg-btn-sm"
                data-testid="hg-uc-view-current-update-center-btn"
                onClick={onClearFocusedBatch}
              >
                查看更新中心
              </button>
            </div>
          )}
        </div>
      ) : batch && batchProgress && (
        <div
          className={`hg-uc-batch-banner ${activeBatch ? 'is-active' : ''} ${batch.status === 'failed' ? 'is-failed' : ''}`}
          data-testid="hg-uc-batch-banner"
        >
          {batch.status === 'failed' ? (
            <>
              <div
                className="hg-sr-only"
                role="alert"
                aria-atomic="true"
                data-testid="hg-uc-batch-alert"
              >
                {batchFailureAlertText}
              </div>
              <div key="batch-head-failed" className="hg-uc-batch-head">
                <span className="hg-uc-batch-head-left">
                  <HyperGlassIcon name="alert-triangle" size={15} />
                  <span>批量更新未全部完成</span>
                </span>
                <span className="tabular-nums">
                  {batchProgress.doneCount}/{batchProgress.totalCount}
                </span>
              </div>
            </>
          ) : (
            <div
              key="batch-head-status"
              className="hg-uc-batch-head"
              role="status"
              aria-atomic="true"
            >
              <span className="hg-uc-batch-head-left">
                {activeBatch ? (
                  <HyperGlassIcon name="spinner" size={15} className="hg-spin" />
                ) : (
                  <HyperGlassIcon name="check-circle" size={15} />
                )}
                <span>
                  {batch.status === 'waiting_hub_restart'
                    ? '正在升级 Hub 本体并等待重启续跑'
                    : batch.status === 'running'
                      ? '批量更新执行中'
                      : batch.status === 'cancelled'
                        ? '批量更新已取消'
                        : '最近一次批量更新已完成'}
                </span>
              </span>
              <span className="tabular-nums">
                {batchProgress.doneCount}/{batchProgress.totalCount}
              </span>
            </div>
          )}

          {batchProgress.mode === 'determinate' ? (
            <ProgressBar
              ariaLabel="批量更新总进度"
              model={{
                kind: 'task',
                fillPercent: batchProgress.percent,
                tone: batch.status === 'failed' ? 'danger' : batch.status === 'completed' ? 'ok' : 'primary',
                valueLabel: `${batchProgress.percent}%`,
                statusLabel: null,
                captionLabel: null,
              }}
            />
          ) : (
            <div className="hg-op-indeterminate-track" role="progressbar" aria-label="批量更新等待中">
              <div className="hg-op-indeterminate-bar" />
            </div>
          )}

          {batch.status === 'waiting_hub_restart' && (
            <div className="hg-uc-batch-note">
              Hub 升级完成重启后会自动接力更新剩余插件，可放心关闭此窗口。
            </div>
          )}

          <ul className="hg-uc-batch-items">
            {batch.items.map((item) => {
              const showItemError =
                (item.status === 'failed' || item.status === 'interrupted') &&
                Boolean(item.error);
              return (
                <li
                  key={item.targetKey}
                  className={`hg-uc-batch-item${showItemError ? ' has-error' : ''}`}
                >
                  <div className="hg-uc-batch-item-main">
                    <span className="hg-uc-batch-item-name">
                      <span>{item.name}</span>
                      <small className="tabular-nums">
                        {formatVersionTransition(item.fromVersion, item.toVersion)}
                      </small>
                    </span>
                    <span className={`hg-uc-batch-item-status is-${item.status} tabular-nums`}>
                      {item.status === 'running' && item.percent != null
                        ? `${item.stage || '更新中'} ${Math.round(item.percent)}%`
                        : item.stage || BATCH_STATUS_LABELS[item.status]}
                    </span>
                  </div>
                  {showItemError && (
                    <div
                      className="hg-uc-batch-item-error"
                      data-testid={`hg-uc-batch-error-${item.targetKey}`}
                    >
                      {item.error}
                    </div>
                  )}
                </li>
              );
            })}
          </ul>

          {!activeBatch && retryableTargets.length > 0 && (
            <div className="hg-uc-batch-actions">
              <button
                type="button"
                className="hg-btn hg-btn-primary hg-btn-sm"
                data-testid="hg-uc-retry-failed-btn"
                disabled={batchBusy || reconnectingHub}
                onClick={() => triggerBatch(retryableTargets)}
              >
                <HyperGlassIcon
                  name={batchBusy ? 'spinner' : 'refresh'}
                  size={14}
                  className={batchBusy ? 'hg-spin' : undefined}
                />
                <span>
                  {retryableTargets.length > 1
                    ? `重试失败项（${retryableTargets.length}）`
                    : '重试失败项'}
                </span>
              </button>
            </div>
          )}
        </div>
      )}

      <div className="hg-uc-tabs-wrap">
        <SegmentedControl
          role="tablist"
          idPrefix="hg-uc"
          ariaLabel="更新中心视图切换"
          value={activeTab}
          onChange={setActiveTab}
          options={[
            {
              id: 'updates',
              label: '更新列表',
              count: eligiblePending.length > 0 ? eligiblePending.length : undefined,
              testId: 'hg-uc-tab-updates',
            },
            {
              id: 'auto',
              label: '自动更新',
              testId: 'hg-uc-tab-auto',
            },
          ]}
        />
      </div>

      <div
        role="tabpanel"
        id={segmentedPanelId('hg-uc', 'updates')}
        aria-labelledby={segmentedTabId('hg-uc', 'updates')}
        hidden={activeTab !== 'updates'}
        data-testid={activeTab === 'updates' ? 'hg-uc-panel-updates' : undefined}
      >
        {activeTab === 'updates' ? (
          <>
          <section className="hg-uc-section">
            <div className="hg-uc-section-head">
              <div className="hg-uc-section-title">
                {eligibleKeys.length > 0 ? (
                  <HyperGlassCheckbox
                    id="hg-uc-select-all"
                    testId="hg-uc-select-all"
                    checked={allSelected}
                    indeterminate={someSelected}
                    disabled={activeBatch || batchBusy || reconnectingHub}
                    onChange={toggleAll}
                    label={<span>待更新（{pendingUpdates.length}）</span>}
                  />
                ) : (
                  <span>待更新（{pendingUpdates.length}）</span>
                )}
              </div>
            </div>

            {pendingUpdates.length === 0 ? (
              <div className="hg-uc-empty">所有未忽略的组件均已是最新版本</div>
            ) : (
              <div className="hg-uc-list">
                {pendingUpdates.map((entry) => {
                  const key = entry.item.targetKey;
                  const fromVer =
                    entry.kind === 'hub' ? entry.item.currentVersion : entry.item.installedVersion;
                  const toVer = entry.item.latestVersion || fromVer;
                  const canSelect = entry.item.eligible && !activeBatch && !batchBusy && !reconnectingHub;
                  const requiresHubUpgrade =
                    entry.kind === 'plugin' && Boolean(entry.item.requiresHubUpgrade);
                  const hubReqId = requiresHubUpgrade ? `hg-uc-hub-req-${key}` : undefined;
                  const rowActionLocked = activeBatch || batchBusy || reconnectingHub;

                  return (
                    <div
                      key={key}
                      className={`hg-uc-row${!entry.item.eligible ? ' is-disabled' : ''}`}
                      data-testid={`hg-uc-row-${key}`}
                    >
                      <div className="hg-uc-check-wrap">
                        <HyperGlassCheckbox
                          id={`hg-uc-check-${key}`}
                          testId={`hg-uc-check-${key}`}
                          ariaLabel={`选择更新 ${entry.item.name}`}
                          checked={selectedKeys.has(key)}
                          disabled={!canSelect}
                          onChange={(checked) => toggleOne(key, checked)}
                        />
                      </div>
                      {renderEntryIcon(entry)}
                      <div className="hg-uc-row-main">
                        <div className="hg-uc-row-title-line">
                          <span className="hg-uc-row-name">{entry.item.name}</span>
                          {renderSourcePill(entry)}
                          {requiresHubUpgrade && (
                            <span className="hg-uc-pill is-third">需先升 Hub</span>
                          )}
                        </div>
                        <div className="hg-uc-row-sub tabular-nums">
                          {formatVersionTransition(fromVer, toVer)}
                        </div>
                        {requiresHubUpgrade && (
                          <div id={hubReqId} className="hg-uc-row-warn">
                            {HUB_UPGRADE_GUIDANCE_TEXT}
                          </div>
                        )}
                        {entry.item.ineligibleReason && (
                          <div className="hg-uc-row-warn">{entry.item.ineligibleReason}</div>
                        )}
                      </div>
                      <div className="hg-uc-row-actions">
                        {entry.item.eligible && (
                          <button
                            type="button"
                            className="hg-btn hg-btn-primary hg-btn-sm"
                            disabled={rowActionLocked}
                            aria-disabled={requiresHubUpgrade ? 'true' : undefined}
                            aria-describedby={hubReqId}
                            onClick={() => {
                              triggerRowUpdate(entry, triggerBatch);
                            }}
                          >
                            更新
                          </button>
                        )}
                        {renderRowMenu(entry, 'pending')}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          {ignoredItems.length > 0 && (
            <section className="hg-uc-section" data-testid="hg-uc-ignored-section">
              <div className="hg-uc-section-head">
                <button
                  type="button"
                  className="hg-uc-section-toggle"
                  aria-expanded={ignoredOpen}
                  onClick={() => setIgnoredOpen((prev) => !prev)}
                >
                  <HyperGlassIcon name={ignoredOpen ? 'chevron-down' : 'chevron-right'} size={14} />
                  <span>已忽略（{ignoredItems.length}）</span>
                </button>
              </div>
              {ignoredOpen && (
                <div className="hg-uc-list">
                  {ignoredItems.map((entry) => {
                    const key = entry.item.targetKey;
                    const fromVer =
                      entry.kind === 'hub' ? entry.item.currentVersion : entry.item.installedVersion;
                    const latestVer = entry.item.latestVersion;
                    return (
                      <div key={key} className="hg-uc-row is-disabled" data-testid={`hg-uc-ignored-${key}`}>
                        {renderEntryIcon(entry)}
                        <div className="hg-uc-row-main">
                          <div className="hg-uc-row-title-line">
                            <span className="hg-uc-row-name">{entry.item.name}</span>
                            <span className="hg-uc-pill is-ignored">
                              {formatIgnoreRuleLabel(entry.item.ignoreRule)}
                            </span>
                          </div>
                          <div className="hg-uc-row-sub tabular-nums">
                            {entry.item.hasUpdate && latestVer
                              ? `当前 ${fromVer} · 远端新版本 ${latestVer}`
                              : `当前版本 ${fromVer}`}
                          </div>
                        </div>
                        <div className="hg-uc-row-actions">
                          {entry.item.canCheck && (
                            <button
                              id={`hg-uc-check-btn-${key}`}
                              type="button"
                              className="hg-btn hg-btn-glass hg-btn-sm"
                              data-testid={`hg-uc-check-btn-${key}`}
                              disabled={checkingTargetKey === key || activeBatch || batchBusy || reconnectingHub}
                              onClick={() => void onCheckSingle(entry, `hg-uc-check-btn-${key}`)}
                            >
                              检查
                            </button>
                          )}
                          <button
                            type="button"
                            className="hg-btn hg-btn-glass hg-btn-sm"
                            disabled={ignoringTargetKey === key || reconnectingHub}
                            onClick={() => void onSetIgnore(key, 'none')}
                          >
                            取消忽略
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </section>
          )}

          {upToDateItems.length > 0 && (
            <section className="hg-uc-section" data-testid="hg-uc-uptodate-section">
              <div className="hg-uc-section-head">
                <button
                  type="button"
                  className="hg-uc-section-toggle"
                  aria-expanded={upToDateOpen}
                  onClick={() => setUpToDateOpen((prev) => !prev)}
                >
                  <HyperGlassIcon name={upToDateOpen ? 'chevron-down' : 'chevron-right'} size={14} />
                  <span>已是最新（{upToDateItems.length}）</span>
                </button>
              </div>
              {upToDateOpen && (
                <div className="hg-uc-list">
                  {upToDateItems.map((entry) => {
                    const key = entry.item.targetKey;
                    const curVer =
                      entry.kind === 'hub' ? entry.item.currentVersion : entry.item.installedVersion;
                    return (
                      <div key={key} className="hg-uc-row">
                        {renderEntryIcon(entry)}
                        <div className="hg-uc-row-main">
                          <div className="hg-uc-row-title-line">
                            <span className="hg-uc-row-name">{entry.item.name}</span>
                            {renderSourcePill(entry)}
                          </div>
                          <div className="hg-uc-row-sub tabular-nums">当前版本 {curVer}</div>
                          {entry.item.ineligibleReason && (
                            <div className="hg-uc-row-warn">{entry.item.ineligibleReason}</div>
                          )}
                        </div>
                        <div className="hg-uc-row-actions">
                          {renderRowMenu(entry, 'uptodate')}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </section>
          )}
          </>
        ) : null}
      </div>

      <div
        className="hg-uc-auto-panel"
        role="tabpanel"
        id={segmentedPanelId('hg-uc', 'auto')}
        aria-labelledby={segmentedTabId('hg-uc', 'auto')}
        hidden={activeTab !== 'auto'}
        data-testid={activeTab === 'auto' ? 'hg-uc-panel-auto' : undefined}
      >
        {activeTab === 'auto' ? (
          <>
          <div className="hg-uc-auto-switches">
            <label className="hg-ups-switch-label hg-uc-switch-row" htmlFor="hub-auto-update-switch">
              <span className="hg-ups-switch-copy">
                <span className="hg-ups-switch-title">自动更新 Hub</span>
                <span className="hg-ups-switch-note">识别设备空闲时段后，不定期检查并自动更新 Hub 稳定版</span>
              </span>
              <span className="hg-ups-switch-control">
                <input
                  id="hub-auto-update-switch"
                  data-testid="hub-auto-update-switch"
                  type="checkbox"
                  role="switch"
                  aria-label="自动更新 Hub"
                  className="hg-ups-checkbox"
                  checked={autoConfig.autoUpdateHub}
                  disabled={autoDisabled}
                  onChange={(e) => void onUpdateAutoConfig({ autoUpdateHub: e.target.checked })}
                />
                <span className="hg-ups-slider" aria-hidden="true" />
              </span>
            </label>

            <label className="hg-ups-switch-label hg-uc-switch-row" htmlFor="plugin-auto-update-switch">
              <span className="hg-ups-switch-copy">
                <span className="hg-ups-switch-title">自动更新插件</span>
                <span className="hg-ups-switch-note">设备与插件空闲时自动升级兼容版本，默认仅更新内置第一方源（已忽略项会自动跳过）</span>
              </span>
              <span className="hg-ups-switch-control">
                <input
                  id="plugin-auto-update-switch"
                  data-testid="plugin-auto-update-switch"
                  type="checkbox"
                  role="switch"
                  aria-label="自动更新插件"
                  className="hg-ups-checkbox"
                  checked={autoConfig.autoUpdatePlugins}
                  disabled={autoDisabled}
                  onChange={(e) => void onUpdateAutoConfig({ autoUpdatePlugins: e.target.checked })}
                />
                <span className="hg-ups-slider" aria-hidden="true" />
              </span>
            </label>

            {autoConfig.autoUpdatePlugins && (
              <div className="hg-uc-auto-sub">
                <HyperGlassCheckbox
                  id="plugin-auto-update-third-party"
                  testId="plugin-auto-update-third-party"
                  checked={autoConfig.includeThirdPartySources}
                  disabled={autoDisabled}
                  onChange={(checked) => void onUpdateAutoConfig({ includeThirdPartySources: checked })}
                  label={(
                    <span className="hg-uc-auto-sub-label">
                      <strong>允许自动更新第三方软件源插件</strong>
                      <span>仅包含已启用且公钥已信任的订阅源；不兼容或已忽略的版本仍会跳过</span>
                    </span>
                  )}
                />
              </div>
            )}
          </div>

          {autoError && <div className="hg-uc-error" role="alert">{autoError}</div>}

          {autoState && (
            <>
              <div className="hg-uc-auto-card">
                <div className="hg-uc-auto-section-title">智能空闲调度状态</div>
                <dl className="hg-uc-auto-meta">
                  <dt>识别空闲时段</dt>
                  <dd className="tabular-nums">
                    {autoState.idleProfile.windowLabel}
                    {autoState.idleProfile.learning
                      ? `（学习中 ${autoState.idleProfile.sampleHours}/${autoState.idleProfile.requiredSampleHours} 小时）`
                      : `（已学习 ${autoState.idleProfile.sampleHours} 小时）`}
                  </dd>
                  <dt>当前空闲状态</dt>
                  <dd>
                    {autoState.idleProfile.currentlyIdle
                      ? '当前满足系统空闲条件'
                      : autoState.idleProfile.idleReason || '暂未进入空闲更新窗口'}
                  </dd>
                  <dt>上次自动检查</dt>
                  <dd className="tabular-nums">{formatAutoUpdateTimestamp(autoState.lastCheckAt)}</dd>
                  <dt>下次预计检查</dt>
                  <dd className="tabular-nums">{formatAutoUpdateTimestamp(autoState.nextCheckAt)}</dd>
                </dl>
              </div>

              {autoState.pausedTargets.length > 0 && (
                <div className="hg-uc-auto-card hg-uc-auto-paused">
                  <div className="hg-uc-auto-section-title">已暂停自动重试的版本</div>
                  <ul>
                    {autoState.pausedTargets.map((item) => (
                      <li key={item.targetKey}>
                        <strong>{item.targetName}</strong>
                        <span className="tabular-nums"> {item.version}</span>
                        <span>：{item.reason}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              <div className="hg-uc-auto-card hg-uc-auto-history">
                <div className="hg-uc-auto-section-title">最近自动更新记录</div>
                {autoState.history.length === 0 ? (
                  <p className="hg-uc-auto-empty">暂无自动更新或跳过记录</p>
                ) : (
                  <ul>
                    {autoState.history.map((item, idx) => {
                      const meta = autoUpdateHistoryStatusMeta(item.status);
                      return (
                        <li key={`${item.timestamp}-${item.targetId}-${idx}`}>
                          <div className="hg-uc-history-head">
                            <span className="hg-uc-history-name">
                              {item.targetName}
                              <small className="tabular-nums">
                                {' '}
                                {formatVersionTransition(item.fromVersion, item.toVersion)}
                              </small>
                            </span>
                            <span className={`hg-uc-history-badge is-${meta.tone}`}>
                              {meta.label}
                            </span>
                          </div>
                          <div className="hg-uc-history-meta">
                            <span className="tabular-nums">{formatAutoUpdateTimestamp(item.timestamp)}</span>
                            {item.reason && <span> · {item.reason}</span>}
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>
            </>
          )}
          </>
        ) : null}
      </div>
    </HyperGlassModal>
  );
}
