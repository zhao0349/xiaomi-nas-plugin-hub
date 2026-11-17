import React, { useEffect, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { FolderBrowserModal } from '../components/FolderBrowserModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { useModalKeyboardFocus } from '../components/useModalKeyboardFocus';
import {
  CLOUD_SYNC_PROVIDERS,
  type CloudLogoutRecoveryActionType,
  type CloudSyncExceptionType,
  type CloudSyncLogoutFailureType,
  type CloudSyncProviderId,
  type CloudSyncState,
  type CloudSyncTask,
  closeCloudLogoutModal,
  connectCloudSyncAccount,
  createInitialCloudSyncState,
  DEFAULT_NAS_DIRECTORIES,
  EMPTY_NAS_DIRECTORIES,
  executeCloudLogoutRecoveryAction,
  executeCloudLogoutSuccess,
  formatWorkbenchMutationFeedback,
  getActiveAccountTasks,
  getCloudExceptionPresentation,
  getCloudLogoutModalPresentation,
  openChangeAppIdFlow,
  openCloudLogoutModal,
  resolveTaskProgressPresentation,
  resolveVerifyAppIdFailure,
  resolveVerifyAppIdSuccess,
  setCloudLogoutWipeOption,
  startVerifyAppId,
  WEBDAV_SCHEDULE_OPTIONS,
  type WebdavDirection,
  type WebdavSchedule,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';

export interface CloudSyncWorkbenchProps {
  providerId: CloudSyncProviderId;
  executionMode?: WorkbenchExecutionMode;
}

const DEFAULT_CLOUD_DIRECTORIES: readonly string[] = [
  '/Backup/MiNAS_Photos',
  '/Backup/MiNAS_Video',
  '/StudioBackup/Archive',
  '/Documents/Synced',
] as const;

export const CloudSyncWorkbench: React.FC<CloudSyncWorkbenchProps> = ({
  providerId,
  executionMode = 'live',
}) => {
  const providerMeta = CLOUD_SYNC_PROVIDERS[providerId];
  const [state, setState] = useState<CloudSyncState>(() =>
    createInitialCloudSyncState(providerId, executionMode),
  );
  const [guideExpanded, setGuideExpanded] = useState<boolean>(false);
  const [hadPreviousConnection, setHadPreviousConnection] = useState<boolean>(
    () => executionMode === 'demo',
  );
  const [newTaskModalOpen, setNewTaskModalOpen] = useState<boolean>(false);
  const [newTaskName, setNewTaskName] = useState<string>(`${providerMeta.providerName}增量同步`);
  const [newTaskDirection, setNewTaskDirection] = useState<WebdavDirection>('upload');
  const [newTaskNasPath, setNewTaskNasPath] = useState<string>(() =>
    executionMode === 'demo' ? '/nas/pool0/u10001/data/Photos' : '',
  );
  const [newTaskCloudPath, setNewTaskCloudPath] = useState<string>(() =>
    executionMode === 'demo' ? '/Backup/MiNAS_Photos' : '',
  );
  const [newTaskSchedule, setNewTaskSchedule] = useState<WebdavSchedule>('6h');
  const [folderPickerTarget, setFolderPickerTarget] = useState<'nas' | 'cloud' | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    setState(createInitialCloudSyncState(providerId, executionMode));
    setGuideExpanded(false);
    setHadPreviousConnection(executionMode === 'demo');
    setNewTaskName(`${providerMeta.providerName}增量同步`);
    setNewTaskDirection('upload');
    setNewTaskNasPath(executionMode === 'demo' ? '/nas/pool0/u10001/data/Photos' : '');
    setNewTaskCloudPath(executionMode === 'demo' ? '/Backup/MiNAS_Photos' : '');
    setNewTaskSchedule('6h');
    setNewTaskModalOpen(false);
    setFolderPickerTarget(null);
    setNotice(null);
  }, [providerId, executionMode, providerMeta.providerName]);

  const logoutDialogRef = useRef<HTMLDivElement | null>(null);
  const newTaskDialogRef = useRef<HTMLDivElement | null>(null);

  const { restoreTriggerFocus: restoreLogoutTriggerFocus } = useModalKeyboardFocus({
    layerId: `cloudsync-logout-modal-${providerId}`,
    isOpen: state.logoutModalOpen,
    dialogRef: logoutDialogRef,
    triggerElementId: 'cloudsync-open-logout-modal-btn',
    disabled: state.logoutBusy,
    onCancel: () => {
      setState((prev) => closeCloudLogoutModal(prev));
    },
  });

  const { restoreTriggerFocus: restoreNewTaskTriggerFocus } = useModalKeyboardFocus({
    layerId: `cloudsync-new-task-modal-${providerId}`,
    isOpen: newTaskModalOpen,
    dialogRef: newTaskDialogRef,
    triggerElementId: 'cloudsync-open-new-task-btn',
    disabled: folderPickerTarget !== null,
    onCancel: () => {
      if (folderPickerTarget === null) {
        setNewTaskModalOpen(false);
      }
    },
  });

  const activeTasks = getActiveAccountTasks(state);
  const logoutModalPresentation = getCloudLogoutModalPresentation(state);
  const knownAccountIds = Object.keys(state.knownAccounts);

  const handleOpenChangeAppId = () => {
    setHadPreviousConnection(state.phase === 'connected' || Boolean(state.activeAccount));
    setState((prev) => openChangeAppIdFlow(prev));
  };

  const handleVerifyAndContinue = () => {
    const raw = state.appIdInput.trim();
    setState((prev) => startVerifyAppId(prev, raw));

    if (!raw) {
      setState((prev) => resolveVerifyAppIdFailure(prev, 'invalid_app_id'));
      return;
    }
    if (executionMode === 'live') {
      setState((prev) => resolveVerifyAppIdFailure(prev, 'network_error'));
      setNotice(
        formatWorkbenchMutationFeedback(
          'live',
          `${providerMeta.providerName} App ID 服务端预校验`,
          '',
        ).message,
      );
      return;
    }
    if (raw.toLowerCase().includes('invalid') || raw.length < 4) {
      setState((prev) => resolveVerifyAppIdFailure(prev, 'invalid_app_id'));
      return;
    }
    if (raw.toLowerCase().includes('neterr') || raw.toLowerCase().includes('timeout')) {
      setState((prev) => resolveVerifyAppIdFailure(prev, 'network_error'));
      return;
    }

    setState((prev) => resolveVerifyAppIdSuccess(prev, raw));
    setNotice(
      `[演示模拟] App ID「${raw}」沙箱验证通过（当前展示为示意二维码，非真实开放平台授权码）。`,
    );
  };

  const handleTriggerException = (exceptionType: CloudSyncExceptionType) => {
    if (executionMode !== 'demo') {
      return;
    }
    setState((prev) => ({
      ...prev,
      phase: 'exception',
      exceptionType,
    }));
  };

  const handleExceptionPrimaryAction = (
    action: 'change_app_id' | 'rescan_qr' | 'retry_connect',
  ) => {
    if (action === 'change_app_id') {
      handleOpenChangeAppId();
      return;
    }
    if (action === 'rescan_qr') {
      if (executionMode === 'live') {
        setNotice(
          formatWorkbenchMutationFeedback(
            'live',
            `重新获取${providerMeta.providerName}扫码授权码`,
            '',
          ).message,
        );
        return;
      }
      setState((prev) => ({
        ...prev,
        phase: 'qr_connecting',
        qrExpired: false,
        exceptionType: null,
      }));
      return;
    }
    // retry_connect
    if (executionMode === 'live') {
      setNotice(
        formatWorkbenchMutationFeedback(
          'live',
          `${providerMeta.providerName}连接重连`,
          '',
        ).message,
      );
      return;
    }
    const fallbackAccountId =
      state.activeAccount?.accountId ?? knownAccountIds[0] ?? `${providerId}-acct-main`;
    setState((prev) => connectCloudSyncAccount(prev, fallbackAccountId));
    setNotice(`[演示模拟] 已恢复与${providerMeta.providerName}的连接（非真实设备状态）。`);
  };

  const handleConfirmLogout = () => {
    if (executionMode === 'live') {
      setState((prev) => ({
        ...prev,
        logoutBusy: false,
        logoutFailure: 'timeout_unknown',
      }));
      setNotice(
        formatWorkbenchMutationFeedback(
          'live',
          state.logoutWipeLocalData ? '清理并退出云盘账号' : '保存断点并退出云盘账号',
          '',
        ).message,
      );
      return;
    }

    setState((prev) => executeCloudLogoutSuccess(prev));
    setNotice(
      state.logoutWipeLocalData
        ? `[演示模拟] 已清理此账号的本地任务、断点与缓存，并退出${providerMeta.providerName}账号（非真实设备状态）。`
        : `[演示模拟] 已暂停同步任务并保存断点进度，账号已退出（非真实设备状态）。`,
    );
  };

  const handleLogoutRecoveryAction = (actionType: CloudLogoutRecoveryActionType) => {
    setState((prev) => {
      const result = executeCloudLogoutRecoveryAction(prev, actionType, {
        executionMode,
        reconciliationStatus: executionMode === 'demo' ? 'confirmed_connected' : 'unavailable',
      });
      setNotice(result.notice);
      return result.state;
    });
  };

  const handleSimulateLogoutFailure = (failureType: CloudSyncLogoutFailureType) => {
    if (executionMode !== 'demo') {
      return;
    }
    setState((prev) => ({
      ...prev,
      logoutBusy: false,
      logoutFailure: failureType,
    }));
  };

  const handleCreateSyncTask = () => {
    if (!state.activeAccount || !newTaskName.trim()) {
      return;
    }
    if (executionMode === 'live') {
      setNotice(
        formatWorkbenchMutationFeedback(
          'live',
          `创建${providerMeta.providerName}同步任务`,
          '',
        ).message,
      );
      return;
    }
    const acctId = state.activeAccount.accountId;
    const created: CloudSyncTask = {
      id: `${providerId}-task-${Date.now()}`,
      accountId: acctId,
      name: newTaskName.trim(),
      direction: newTaskDirection,
      nasPath: newTaskNasPath,
      cloudPath: newTaskCloudPath,
      schedule: newTaskSchedule,
      percent: 88,
      serverConfirmedCompleted: false,
      status: 'transferring',
      lastRunText: '正在同步增量文件 (88%)…',
    };

    setState((prev) => ({
      ...prev,
      tasksByAccountId: {
        ...prev.tasksByAccountId,
        [acctId]: [created, ...(prev.tasksByAccountId[acctId] ?? [])],
      },
    }));
    setNewTaskModalOpen(false);
    restoreNewTaskTriggerFocus();
    setNotice(
      `[演示模拟] 已为账号「${state.activeAccount.accountName}」创建同步任务：${created.name}（非真实设备状态）`,
    );
  };

  return (
    <div className="hg-workbench-stack" data-testid={`cloudsync-workbench-${providerId}`}>
      {notice ? (
        <div className="hg-modal-info-box" role="status" data-testid="cloudsync-notice">
          {notice}
        </div>
      ) : null}

      {/* Top Account & Connection Card */}
      <section className="hg-dm-panel" data-testid="cloudsync-top-card">
        {/* Phase 1: Unconfigured or Changing App ID */}
        {state.phase === 'unconfigured' || state.phase === 'changing_app_id' ? (
          <div data-testid="cloudsync-appid-Config-view">
            <div className="hg-dm-panel-head">
              <div className="hg-dm-panel-title-wrap">
                <span className="hg-dm-section-icon">
                  <HyperGlassIcon name="plugin-backup" size={18} />
                </span>
                <div>
                  <h3 className="hg-dm-panel-title">{providerMeta.workbenchTitle}</h3>
                  <p className="hg-dm-panel-kicker">
                    配置 {providerMeta.providerName} 开放平台 App ID（先验证、后落盘，验证失败绝不覆盖原配置）
                  </p>
                </div>
              </div>

              <button
                type="button"
                className="hg-btn hg-btn-sm"
                onClick={() => setGuideExpanded((v) => !v)}
                data-testid="cloudsync-toggle-guide-btn"
              >
                查看申请说明
              </button>
            </div>

            {hadPreviousConnection ? (
              <div
                className="hg-modal-info-box"
                style={{ marginBottom: 12 }}
                data-testid="cloudsync-change-appid-pre-notice"
              >
                更换成功后需重新扫码，已同步文件保留。
              </div>
            ) : null}

            {guideExpanded ? (
              <div
                className="hg-modal-info-box"
                style={{ marginBottom: 12 }}
                data-testid="cloudsync-appid-guide-box"
              >
                <strong style={{ display: 'block', marginBottom: 6, color: 'var(--text-primary)' }}>
                  {providerMeta.guideTitle}
                </strong>
                <div className="hg-completed-path-list">
                  {providerMeta.guideSteps.map((step) => (
                    <span key={step}>{step}</span>
                  ))}
                </div>
              </div>
            ) : null}

            <div className="hg-workbench-stack" style={{ gap: 12 }}>
              <div>
                <label className="hg-field-label" htmlFor={`appid-input-${providerId}`}>
                  App ID（当前已保存：<span className="hg-tabular-nums">{state.savedAppId || '未配置（真实设备模式待接入服务端状态）'}</span>）
                </label>
                <input
                  id={`appid-input-${providerId}`}
                  type="text"
                  className="hg-input hg-tabular-nums"
                  placeholder={providerMeta.appIdPlaceholder}
                  value={state.appIdInput}
                  onChange={(e) =>
                    setState((prev) => ({
                      ...prev,
                      appIdInput: e.target.value,
                      appIdVerifyError: null,
                    }))
                  }
                  data-testid="cloudsync-appid-input"
                />
              </div>

              {state.appIdVerifyError ? (
                <div
                  className="hg-modal-danger-box"
                  role="alert"
                  data-testid="cloudsync-appid-verify-error"
                >
                  {state.appIdVerifyError}
                </div>
              ) : null}

              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, justifyContent: 'space-between' }}>
                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary"
                    disabled={state.isVerifyingAppId}
                    onClick={handleVerifyAndContinue}
                    data-testid="cloudsync-verify-continue-btn"
                  >
                    {state.isVerifyingAppId ? '正在验证…' : '验证并继续'}
                  </button>
                  {state.activeAccount ? (
                    <button
                      type="button"
                      className="hg-btn hg-btn-ghost"
                      onClick={() =>
                        setState((prev) => ({
                          ...prev,
                          phase: 'connected',
                          appIdInput: prev.savedAppId,
                          appIdVerifyError: null,
                        }))
                      }
                      data-testid="cloudsync-cancel-change-appid-btn"
                    >
                      返回已连接状态
                    </button>
                  ) : null}
                </div>

                {/* Quick verification test triggers for invalid vs network error (Demo only) */}
                {executionMode === 'demo' ? (
                  <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-ghost"
                      onClick={() =>
                        setState((prev) => resolveVerifyAppIdFailure(prev, 'invalid_app_id'))
                      }
                      data-testid="cloudsync-sim-invalid-appid-btn"
                    >
                      模拟无效 App ID
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-ghost"
                      onClick={() =>
                        setState((prev) => resolveVerifyAppIdFailure(prev, 'network_error'))
                      }
                      data-testid="cloudsync-sim-neterr-appid-btn"
                    >
                      模拟验证网络异常
                    </button>
                  </div>
                ) : null}
              </div>
            </div>
          </div>
        ) : null}

        {/* Phase 2: QR Connecting */}
        {state.phase === 'qr_connecting' ? (
          <div data-testid="cloudsync-qr-connecting-view">
            <div className="hg-dm-panel-head">
              <div className="hg-dm-panel-title-wrap">
                <span className="hg-dm-section-icon">
                  <HyperGlassIcon name="qr-code" size={18} />
                </span>
                <div>
                  <h3 className="hg-dm-panel-title" data-testid="cloudsync-connect-heading">
                    {providerMeta.connectHeading}
                  </h3>
                  <p className="hg-dm-panel-kicker hg-tabular-nums">
                    当前使用 App ID：{state.savedAppId}
                  </p>
                </div>
              </div>

              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <span className="hg-dm-status-pill hg-pill-system" data-testid="cloudsync-qr-status-pill">
                  等待授权
                </span>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={handleOpenChangeAppId}
                  data-testid="cloudsync-qr-change-appid-btn"
                >
                  更换 App ID
                </button>
              </div>
            </div>

            <div
              style={{
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                gap: 12,
                padding: '12px 0',
              }}
            >
              {/* Pure-white #FFFFFF quiet-zone QR box */}
              <div className="hg-qr-quiet-box" data-testid="cloudsync-qr-quiet-box">
                <svg
                  width="136"
                  height="136"
                  viewBox="0 0 136 136"
                  fill="none"
                  aria-label={`${providerMeta.providerName}授权二维码`}
                >
                  <rect width="136" height="136" fill="#FFFFFF" />
                  <rect x="8" y="8" width="36" height="36" stroke="#111622" strokeWidth="6" />
                  <rect x="20" y="20" width="12" height="12" fill="#111622" />
                  <rect x="92" y="8" width="36" height="36" stroke="#111622" strokeWidth="6" />
                  <rect x="104" y="20" width="12" height="12" fill="#111622" />
                  <rect x="8" y="92" width="36" height="36" stroke="#111622" strokeWidth="6" />
                  <rect x="20" y="104" width="12" height="12" fill="#111622" />
                  <rect x="56" y="20" width="10" height="10" fill="#111622" />
                  <rect x="70" y="34" width="10" height="10" fill="#111622" />
                  <rect x="56" y="56" width="24" height="24" rx="4" fill="#0D6CF2" />
                  <rect x="92" y="60" width="12" height="12" fill="#111622" />
                  <rect x="60" y="94" width="14" height="14" fill="#111622" />
                  <rect x="88" y="92" width="28" height="28" stroke="#111622" strokeWidth="5" />
                </svg>
                {state.qrExpired ? (
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary hg-btn-sm"
                    onClick={() => {
                      if (executionMode === 'live') {
                        setNotice(
                          formatWorkbenchMutationFeedback(
                            'live',
                            `刷新${providerMeta.providerName}扫码授权码`,
                            '',
                          ).message,
                        );
                        return;
                      }
                      setState((prev) => ({
                        ...prev,
                        qrExpired: false,
                        qrCodeToken: `${providerId}-qr-${Date.now()}`,
                      }));
                    }}
                    data-testid="cloudsync-qr-refresh-btn"
                  >
                    二维码已过期 · 重新获取
                  </button>
                ) : null}
              </div>

              <p
                style={{ fontSize: 13, color: 'var(--text-secondary)', textAlign: 'center', margin: 0 }}
                data-testid="cloudsync-qr-mobile-hint"
              >
                请在另一台设备上显示此码，再用手机扫码
              </p>

              <p
                style={{ fontSize: 12, color: 'var(--text-muted)', textAlign: 'center', margin: 0 }}
                data-testid="cloudsync-qr-caption"
              >
                {executionMode === 'demo'
                  ? '演示示意图形 · 非真实开放平台授权二维码'
                  : '等待 NAS 后端服务签发真实设备授权码（未连接后端时此示意图不可扫码）'}
              </p>

              {/* Interactive authorization controls for multi-account isolation verification */}
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, justifyContent: 'center' }}>
                {knownAccountIds.map((acctId, idx) => {
                  const acct = state.knownAccounts[acctId];
                  return (
                    <button
                      key={acctId}
                      type="button"
                      className={idx === 0 ? 'hg-btn hg-btn-primary hg-btn-sm' : 'hg-btn hg-btn-sm'}
                      onClick={() => {
                        if (executionMode === 'live') {
                          setNotice(
                            formatWorkbenchMutationFeedback(
                              'live',
                              `扫码登录 ${acct.accountName}`,
                              '',
                            ).message,
                          );
                          return;
                        }
                        setState((prev) => connectCloudSyncAccount(prev, acctId));
                        setNotice(
                          `[演示模拟] 已模拟扫码连接账号：${acct.accountName}（非真实设备状态）`,
                        );
                      }}
                      data-testid={`cloudsync-connect-account-btn-${idx}`}
                    >
                      {executionMode === 'demo'
                        ? `模拟扫码登录：${acct.accountName}`
                        : `扫码登录：${acct.accountName}`}
                    </button>
                  );
                })}
                {executionMode === 'demo' ? (
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-ghost"
                    onClick={() => setState((prev) => ({ ...prev, qrExpired: true }))}
                    data-testid="cloudsync-expire-qr-btn"
                  >
                    模拟二维码过期
                  </button>
                ) : null}
              </div>
            </div>
          </div>
        ) : null}

        {/* Phase 3: Connected State */}
        {state.phase === 'connected' && state.activeAccount ? (
          <div data-testid="cloudsync-connected-view">
            <div className="hg-dm-panel-head">
              <div className="hg-dm-panel-title-wrap">
                <span className="hg-dm-section-icon">
                  <HyperGlassIcon name="plugin-backup" size={18} />
                </span>
                <div>
                  <h3 className="hg-dm-panel-title">{providerMeta.workbenchTitle}</h3>
                  <p className="hg-dm-panel-kicker hg-tabular-nums" data-testid="cloudsync-active-account-name">
                    当前账号：{state.activeAccount.accountName} · 容量 {state.activeAccount.quotaUsedText} /{' '}
                    {state.activeAccount.quotaTotalText} · App ID: {state.savedAppId}
                  </p>
                </div>
              </div>

              <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
                <span
                  className="hg-dm-status-pill hg-pill-ok"
                  data-testid="cloudsync-connected-badge"
                >
                  ● 已连接
                </span>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={handleOpenChangeAppId}
                  data-testid="cloudsync-change-appid-btn"
                >
                  更换 App ID
                </button>
                <button
                  id="cloudsync-open-logout-modal-btn"
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => setState((prev) => openCloudLogoutModal(prev))}
                  data-testid="cloudsync-open-logout-modal-btn"
                >
                  退出账号
                </button>
              </div>
            </div>

            {/* Diagnostic / Exception Routing Bar */}
            <div
              style={{
                display: 'flex',
                flexWrap: 'wrap',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 8,
                paddingTop: 4,
              }}
            >
              {executionMode === 'demo' ? (
                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
                  <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>状态巡检演练：</span>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-ghost"
                    onClick={() => handleTriggerException('app_id_invalid')}
                    data-testid="cloudsync-trigger-exc-appid"
                  >
                    App ID 已失效
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-ghost"
                    onClick={() => handleTriggerException('auth_expired')}
                    data-testid="cloudsync-trigger-exc-auth"
                  >
                    授权已失效
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-ghost"
                    onClick={() => handleTriggerException('network_unreachable')}
                    data-testid="cloudsync-trigger-exc-network"
                  >
                    暂时无法连接
                  </button>
                </div>
              ) : (
                <span style={{ fontSize: 12, color: 'var(--text-muted)' }}>
                  真实设备模式下已隐藏故障注入演练控件
                </span>
              )}

              <button
                id="cloudsync-open-new-task-btn"
                type="button"
                className="hg-btn hg-btn-primary hg-btn-sm"
                onClick={() => setNewTaskModalOpen(true)}
                data-testid="cloudsync-open-new-task-btn"
              >
                <HyperGlassIcon name="plus" size={14} />
                <span>新建同步任务</span>
              </button>
            </div>
          </div>
        ) : null}

        {/* Phase 5: Exception Routing View */}
        {state.phase === 'exception' && state.exceptionType ? (
          (() => {
            const exc = getCloudExceptionPresentation(
              providerId,
              state.exceptionType,
              state.activeAccount?.accountName ?? null,
            );
            return (
              <div data-testid="cloudsync-exception-view">
                <div className="hg-dm-panel-head">
                  <div className="hg-dm-panel-title-wrap">
                    <span className="hg-dm-section-icon">
                      <HyperGlassIcon name="shield-check" size={18} />
                    </span>
                    <div>
                      <h3 className="hg-dm-panel-title">{providerMeta.workbenchTitle}</h3>
                      {exc.accountName ? (
                        <p className="hg-dm-panel-kicker">关联账号：{exc.accountName}</p>
                      ) : null}
                    </div>
                  </div>
                  <span
                    className="hg-dm-status-pill hg-pill-warn"
                    data-testid="cloudsync-exception-badge"
                  >
                    {exc.badgeText}
                  </span>
                </div>

                <div className="hg-modal-info-box" style={{ marginBottom: 12 }}>
                  <p style={{ margin: 0 }} data-testid="cloudsync-exception-desc">
                    {exc.description}
                  </p>
                </div>

                <div style={{ display: 'flex', gap: 10 }}>
                  <button
                    type="button"
                    className="hg-btn hg-btn-primary"
                    onClick={() => handleExceptionPrimaryAction(exc.primaryAction)}
                    data-testid="cloudsync-exception-primary-btn"
                  >
                    {exc.primaryButtonLabel}
                  </button>
                </div>
              </div>
            );
          })()
        ) : null}
      </section>

      {/* Bottom Sync Task List Area (Strict Account Isolation) */}
      <section className="hg-dm-panel" data-testid="cloudsync-tasks-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="folder" size={18} />
            </span>
            <div>
              <h3 className="hg-dm-panel-title">同步任务列表</h3>
              <p className="hg-dm-panel-kicker">
                按当前登录网盘账号 (`account_id`) 严格隔离展示，绝不跨账号混显任务记录
              </p>
            </div>
          </div>
        </div>

        {state.phase !== 'connected' || !state.activeAccount ? (
          <div
            className="hg-modal-info-box"
            style={{ textAlign: 'center', padding: '24px 16px' }}
            data-testid="cloudsync-unconnected-tasks-placeholder"
          >
            连接账号后查看同步任务
          </div>
        ) : activeTasks.length === 0 ? (
          <div
            className="hg-modal-info-box"
            style={{ textAlign: 'center', padding: '24px 16px' }}
            data-testid="cloudsync-empty-account-tasks"
          >
            还没有同步任务
          </div>
        ) : (
          <div className="hg-dm-docker-list" data-testid="cloudsync-account-task-list">
            {activeTasks.map((task) => {
              const progress = resolveTaskProgressPresentation(
                task.percent,
                task.serverConfirmedCompleted,
                task.status,
              );
              return (
                <div
                  key={task.id}
                  className="hg-dm-drive-card"
                  data-testid={`cloudsync-task-card-${task.id}`}
                >
                  <div className="hg-dm-drive-head">
                    <div className="hg-dm-drive-title-group">
                      <span className="hg-dm-drive-dev">{task.name}</span>
                      <span className="hg-dm-drive-model hg-tabular-nums">
                        {task.direction === 'upload'
                          ? `NAS (${task.nasPath}) → ${providerMeta.providerName} (${task.cloudPath})`
                          : `${providerMeta.providerName} (${task.cloudPath}) → NAS (${task.nasPath})`}
                      </span>
                    </div>
                    <span
                      className={`hg-dm-status-pill ${
                        progress.tone === 'success'
                          ? 'hg-pill-ok'
                          : progress.tone === 'warning'
                            ? 'hg-pill-warn'
                            : 'hg-pill-system'
                      }`}
                      data-testid={`cloudsync-task-status-${task.id}`}
                    >
                      {progress.statusText}
                    </span>
                  </div>

                  <div className="hg-progress-wrap">
                    <div className="hg-progress-meta hg-tabular-nums">
                      <span>{task.lastRunText}</span>
                      <span>{progress.statusText}</span>
                    </div>
                    <div className="hg-progress-track">
                      <div
                        className={`hg-progress-fill ${
                          progress.tone === 'success'
                            ? 'hg-progress-tone-ok'
                            : progress.tone === 'warning'
                              ? 'hg-progress-tone-warn'
                              : 'hg-progress-tone-primary'
                        }`}
                        style={{ width: `${progress.widthPercent}%` }}
                      />
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* Phase 4: Dual-Level Logout Confirmation Modal (In-Place Mutually Exclusive Replacement) */}
      {state.logoutModalOpen ? (
        <div
          className="hg-modal-backdrop"
          role="presentation"
          onClick={(e) => {
            if (e.target === e.currentTarget && !state.logoutBusy) {
              setState((prev) => closeCloudLogoutModal(prev));
              restoreLogoutTriggerFocus();
            }
          }}
          data-testid="cloudsync-logout-modal"
        >
          <div
            ref={logoutDialogRef}
            className="hg-modal-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="cloudsync-logout-modal-title"
          >
            <div className="hg-modal-header">
              <h3
                id="cloudsync-logout-modal-title"
                className="hg-modal-title"
                data-testid="cloudsync-logout-title"
              >
                {logoutModalPresentation.title}
              </h3>
              <button
                type="button"
                className="hg-modal-close-btn"
                aria-label="关闭退出账号确认弹窗"
                data-autofocus="true"
                disabled={state.logoutBusy}
                onClick={() => {
                  setState((prev) => closeCloudLogoutModal(prev));
                  restoreLogoutTriggerFocus();
                }}
                data-testid="cloudsync-logout-close-btn"
              >
                <HyperGlassIcon name="close" size={16} />
              </button>
            </div>

            <div className="hg-modal-body">
              {/* Custom Super-Ellipse Checkbox Row */}
              <button
                type="button"
                role="checkbox"
                aria-checked={state.logoutWipeLocalData}
                className="hg-checkbox-row"
                onClick={() =>
                  setState((prev) => setCloudLogoutWipeOption(prev, !prev.logoutWipeLocalData))
                }
                data-testid="cloudsync-logout-wipe-checkbox"
              >
                <span
                  className={`hg-checkbox-box ${state.logoutWipeLocalData ? 'is-checked' : ''}`}
                >
                  {state.logoutWipeLocalData ? (
                    <HyperGlassIcon name="check-circle" size={13} />
                  ) : null}
                </span>
                <span className="hg-checkbox-label">
                  {logoutModalPresentation.checkboxLabel}
                </span>
              </button>

              {/* In-Place Mutually Exclusive Body Copy & Completed Paths */}
              <div
                className={
                  state.logoutWipeLocalData ? 'hg-modal-danger-box' : 'hg-modal-info-box'
                }
                data-testid="cloudsync-logout-body-box"
              >
                <p style={{ margin: 0 }} data-testid="cloudsync-logout-body-copy">
                  {logoutModalPresentation.bodyCopy}
                </p>

                {logoutModalPresentation.showCompletedPaths ? (
                  <div style={{ marginTop: 10 }} data-testid="cloudsync-logout-completed-paths">
                    <div
                      style={{
                        fontSize: 12,
                        fontWeight: 600,
                        marginBottom: 4,
                        color: 'var(--text-primary)',
                      }}
                    >
                      {logoutModalPresentation.completedPathsHeader}
                    </div>
                    <div className="hg-completed-path-list hg-tabular-nums">
                      {logoutModalPresentation.formattedCompletedPaths.map((line) => (
                        <div key={line}>• {line}</div>
                      ))}
                    </div>
                  </div>
                ) : null}
              </div>

              {/* Failure Recovery Banner if a logout error occurred (PR #29 Review Item 2) */}
              {logoutModalPresentation.recovery ? (
                <div
                  className="hg-modal-danger-box"
                  role="alert"
                  data-testid="cloudsync-logout-recovery-box"
                >
                  <div style={{ marginBottom: 8 }}>{logoutModalPresentation.recovery.message}</div>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-primary"
                    onClick={() =>
                      handleLogoutRecoveryAction(logoutModalPresentation.recovery!.actionType)
                    }
                    data-testid="cloudsync-logout-recovery-action-btn"
                  >
                    {logoutModalPresentation.recovery.actionLabel}
                  </button>
                </div>
              ) : null}

              {/* Simulation bar for verifying the 3 logout failure recovery paths (Demo only) */}
              {executionMode === 'demo' ? (
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
                  <span style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>异常恢复演练：</span>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-ghost"
                    onClick={() => handleSimulateLogoutFailure('timeout_unknown')}
                    data-testid="cloudsync-sim-logout-timeout"
                  >
                    模拟请求超时
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-ghost"
                    onClick={() => handleSimulateLogoutFailure('cleanup_incomplete')}
                    data-testid="cloudsync-sim-logout-incomplete"
                  >
                    模拟清理未完
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-ghost"
                    onClick={() => handleSimulateLogoutFailure('pause_failed')}
                    data-testid="cloudsync-sim-logout-pause-fail"
                  >
                    模拟暂停失败
                  </button>
                </div>
              ) : null}
            </div>

            {/* Footer: Only Primary Action Button on Right (Cancel via top-right [✕] or Escape) */}
            <div className="hg-modal-footer">
              <button
                type="button"
                disabled={state.logoutBusy}
                className={`hg-btn ${
                  logoutModalPresentation.primaryButtonTone === 'danger'
                    ? 'hg-btn-danger'
                    : 'hg-btn-primary'
                }`}
                onClick={handleConfirmLogout}
                data-testid="cloudsync-logout-primary-btn"
              >
                {logoutModalPresentation.primaryButtonLabel}
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {/* New Cloud Sync Task Modal */}
      {newTaskModalOpen ? (
        <div
          className="hg-modal-backdrop"
          role="presentation"
          onClick={(e) => {
            if (e.target === e.currentTarget && !folderPickerTarget) {
              setNewTaskModalOpen(false);
              restoreNewTaskTriggerFocus();
            }
          }}
          data-testid="cloudsync-new-task-modal"
        >
          <div
            ref={newTaskDialogRef}
            className="hg-modal-dialog"
            role="dialog"
            aria-modal={folderPickerTarget === null ? 'true' : undefined}
            aria-hidden={folderPickerTarget !== null ? 'true' : undefined}
            aria-labelledby="cloudsync-new-task-modal-title"
          >
            <div className="hg-modal-header">
              <h3 id="cloudsync-new-task-modal-title" className="hg-modal-title">
                新建{providerMeta.providerName}同步任务
              </h3>
              <button
                type="button"
                className="hg-modal-close-btn"
                aria-label="关闭新建同步任务弹窗"
                data-autofocus="true"
                onClick={() => {
                  setNewTaskModalOpen(false);
                  restoreNewTaskTriggerFocus();
                }}
              >
                <HyperGlassIcon name="close" size={16} />
              </button>
            </div>

            <div className="hg-modal-body">
              <div>
                <label className="hg-field-label" htmlFor="cloudsync-new-task-name">
                  任务名称
                </label>
                <input
                  id="cloudsync-new-task-name"
                  type="text"
                  className="hg-input"
                  value={newTaskName}
                  onChange={(e) => setNewTaskName(e.target.value)}
                  data-testid="cloudsync-new-task-name-input"
                />
              </div>

              <div>
                <span className="hg-field-label">同步方向</span>
                <div className="hg-segmented-group" role="radiogroup" aria-label="云盘同步方向">
                  <button
                    type="button"
                    className={`hg-segmented-btn ${newTaskDirection === 'upload' ? 'is-active' : ''}`}
                    onClick={() => setNewTaskDirection('upload')}
                  >
                    NAS → {providerMeta.providerName} · 上传
                  </button>
                  <button
                    type="button"
                    className={`hg-segmented-btn ${
                      newTaskDirection === 'download' ? 'is-active' : ''
                    }`}
                    onClick={() => setNewTaskDirection('download')}
                  >
                    {providerMeta.providerName} → NAS · 下载
                  </button>
                </div>
              </div>

              <div>
                <label className="hg-field-label" htmlFor="cloudsync-new-task-nas-path">
                  NAS 目录
                </label>
                <div className="hg-folder-new-row">
                  <input
                    id="cloudsync-new-task-nas-path"
                    type="text"
                    readOnly
                    className="hg-input hg-tabular-nums"
                    value={newTaskNasPath}
                  />
                  <button
                    id="cloudsync-choose-nas-btn"
                    type="button"
                    className="hg-btn"
                    onClick={() => setFolderPickerTarget('nas')}
                    data-testid="cloudsync-choose-nas-btn"
                  >
                    选择目录…
                  </button>
                </div>
              </div>

              <div>
                <label className="hg-field-label" htmlFor="cloudsync-new-task-cloud-path">
                  {providerMeta.providerName}目录
                </label>
                <div className="hg-folder-new-row">
                  <input
                    id="cloudsync-new-task-cloud-path"
                    type="text"
                    readOnly
                    className="hg-input hg-tabular-nums"
                    value={newTaskCloudPath}
                  />
                  <button
                    id="cloudsync-choose-cloud-btn"
                    type="button"
                    className="hg-btn"
                    onClick={() => setFolderPickerTarget('cloud')}
                    data-testid="cloudsync-choose-cloud-btn"
                  >
                    选择目录…
                  </button>
                </div>
              </div>

              <AdaptivePicker
                label="运行计划"
                sheetTitle="选择云同步运行计划"
                variant="wheel"
                options={WEBDAV_SCHEDULE_OPTIONS}
                value={newTaskSchedule}
                onChange={setNewTaskSchedule}
                testId="cloudsync-schedule-picker"
              />
            </div>

            <div className="hg-modal-footer">
              <button
                type="button"
                className="hg-btn hg-btn-ghost"
                onClick={() => {
                  setNewTaskModalOpen(false);
                  restoreNewTaskTriggerFocus();
                }}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                onClick={handleCreateSyncTask}
                data-testid="cloudsync-save-task-btn"
              >
                保存任务
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {folderPickerTarget ? (
        <FolderBrowserModal
          modalId={`cloudsync-folder-modal-${folderPickerTarget}`}
          title={
            folderPickerTarget === 'nas'
              ? '选择 NAS 同步目录'
              : `选择${providerMeta.providerName}远端目录`
          }
          storageLabel={
            folderPickerTarget === 'nas' ? '小米 NAS 本地存储池' : providerMeta.providerName
          }
          directories={
            folderPickerTarget === 'nas'
              ? (executionMode === 'demo' ? DEFAULT_NAS_DIRECTORIES : EMPTY_NAS_DIRECTORIES)
              : (executionMode === 'demo' ? DEFAULT_CLOUD_DIRECTORIES : EMPTY_NAS_DIRECTORIES)
          }
          initialPath={folderPickerTarget === 'nas' ? newTaskNasPath : newTaskCloudPath}
          triggerElementId={
            folderPickerTarget === 'nas'
              ? 'cloudsync-choose-nas-btn'
              : 'cloudsync-choose-cloud-btn'
          }
          executionMode={executionMode}
          onCancel={() => setFolderPickerTarget(null)}
          onConfirm={(selected) => {
            if (folderPickerTarget === 'nas') {
              setNewTaskNasPath(selected);
            } else {
              setNewTaskCloudPath(selected);
            }
            setFolderPickerTarget(null);
          }}
        />
      ) : null}
    </div>
  );
};
