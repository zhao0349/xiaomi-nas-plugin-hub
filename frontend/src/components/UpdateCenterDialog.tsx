import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { focusIfLost, useModalKeyboardFocus } from './useModalKeyboardFocus';
import { formatAutoUpdateTimestamp, type AutoUpdateConfig } from '../lib/autoUpdateState';
import {
  collectRetryableBatchTargets,
  defaultSelectedTargets,
  formatUpdateSummaryText,
  isBatchActive,
  partitionUpdateItems,
  resolveFocusedBatchStatus,
  type FocusedBatchVerificationState,
  type UnifiedUpdateEntry,
  type UpdateCenterSnapshot,
  type UpdateIgnoreMode,
} from '../lib/updateCenterState';
import { HyperGlassIcon } from './HyperGlassIcon';
import { HyperGlassModal } from './HyperGlassModal';
import {
  SegmentedControl,
  segmentedPanelId,
  segmentedTabId,
} from './SegmentedControl';
import { AutoUpdateSettingsSection } from './updateCenter/AutoUpdateSettingsSection';
import { UpdateBatchBanner } from './updateCenter/UpdateBatchBanner';
import { UpdateTargetListSection } from './updateCenter/UpdateTargetListSection';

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

      <UpdateBatchBanner
        batch={batch}
        activeBatch={activeBatch}
        batchBusy={batchBusy}
        reconnectingHub={reconnectingHub}
        isFocusedBatchVerifying={isFocusedBatchVerifying}
        isFocusedBatchUnverified={isFocusedBatchUnverified}
        isFocusedBatchStale={isFocusedBatchStale}
        retryableTargets={retryableTargets}
        onRetryVerifyFocusedBatch={onRetryVerifyFocusedBatch}
        onClearFocusedBatch={onClearFocusedBatch}
        onTriggerBatch={triggerBatch}
      />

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
          <UpdateTargetListSection
            pendingUpdates={pendingUpdates}
            ignoredItems={ignoredItems}
            upToDateItems={upToDateItems}
            eligibleKeys={eligibleKeys}
            selectedKeys={selectedKeys}
            allSelected={allSelected}
            someSelected={someSelected}
            ignoredOpen={ignoredOpen}
            upToDateOpen={upToDateOpen}
            activeBatch={activeBatch}
            batchBusy={batchBusy}
            reconnectingHub={reconnectingHub}
            checkingTargetKey={checkingTargetKey}
            ignoringTargetKey={ignoringTargetKey}
            focusedRow={focusedRow}
            iconUrl={iconUrl}
            onToggleAll={toggleAll}
            onToggleOne={toggleOne}
            onToggleIgnoredOpen={() => setIgnoredOpen((prev) => !prev)}
            onToggleUpToDateOpen={() => setUpToDateOpen((prev) => !prev)}
            onTriggerRowUpdate={(entry) => {
              triggerRowUpdate(entry, triggerBatch);
            }}
            onCheckSingle={onCheckSingle}
            onSetIgnore={onSetIgnore}
          />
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
          <AutoUpdateSettingsSection
            autoState={autoState}
            autoConfig={autoConfig}
            autoDisabled={autoDisabled}
            autoError={autoError}
            onUpdateAutoConfig={onUpdateAutoConfig}
          />
        ) : null}
      </div>
    </HyperGlassModal>
  );
}
