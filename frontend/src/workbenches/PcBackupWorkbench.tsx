import React, { useCallback, useEffect, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { FolderBrowserModal } from '../components/FolderBrowserModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';
import {
  buildPcBackupCompanionRequestHeaders,
  buildPcBackupDraftJob,
  DEFAULT_NAS_DIRECTORIES,
  EMPTY_NAS_DIRECTORIES,
  mergeDirectoryOptions,
  PC_BACKUP_MOBILE_GUIDANCE_TEXT,
  PC_BACKUP_STEP_1_TITLE,
  type PcBackupJobItem,
  resolvePcBackupCompanionToken,
  resolvePcBackupFolderBridgeOutcome,
  resolvePcBackupFolderBridgeTarget,
  resolvePcBackupSourceStepMode,
  resolveTaskProgressPresentation,
  WEBDAV_SCHEDULE_OPTIONS,
  type WebdavSchedule,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';

declare global {
  interface Window {
    __PCBACKUP_COMPANION_TOKEN__?: string;
    xiaomiPcBackupBridge?: {
      selectFolder?: () => Promise<{
        ok?: boolean;
        cancelled?: boolean;
        path?: string | null;
        deviceScope?: string | null;
        errorCode?: string | null;
        error?: string | null;
        retryAfterSec?: number | null;
      }>;
    };
  }
}

function readMetaCompanionToken(): string | null {
  if (typeof document === 'undefined') {
    return null;
  }
  const meta = document.querySelector('meta[name="pcbackup-companion-token"]');
  return meta ? meta.getAttribute('content') : null;
}

export interface PcBackupWorkbenchProps {
  executionMode?: WorkbenchExecutionMode;
}

const SEED_PC_JOBS: PcBackupJobItem[] = [
  {
    id: 'pc-job-1',
    pcName: 'Xiaomi-Book-Pro-16',
    sourcePath: 'D:\\Workspace\\StudioProjects',
    nasTargetPath: '/nas/pool0/u10001/data/WorkArchive/StudioProjects',
    scheduleLabel: '每 6 小时增量同步',
    addedFiles: 42,
    modifiedFiles: 18,
    unchangedFiles: 3810,
    transferredBytesText: '1.84 GB / 1.84 GB',
    percent: 100,
    serverConfirmedCompleted: false,
    status: 'confirming',
    lastSyncAt: '正在校验远端快照完整性…',
  },
  {
    id: 'pc-job-2',
    pcName: 'Desktop-Workstation-RTX',
    sourcePath: 'D:\\LightroomCatalog\\2026_RAW',
    nasTargetPath: '/nas/pool0/u10001/data/Photos/Lightroom_RAW',
    scheduleLabel: '每 24 小时增量同步',
    addedFiles: 128,
    modifiedFiles: 6,
    unchangedFiles: 12450,
    transferredBytesText: '14.20 GB / 14.20 GB',
    percent: 100,
    serverConfirmedCompleted: true,
    status: 'completed',
    lastSyncAt: '今日 04:00 完成 · 零差异',
  },
];

export const PcBackupWorkbench: React.FC<PcBackupWorkbenchProps> = ({
  executionMode = 'live',
}) => {
  const [isMobileViewport, setIsMobileViewport] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth < 640 : false,
  );
  const [localPcPath, setLocalPcPath] = useState<string>('');
  const [companionToken, setCompanionToken] = useState<string>(() =>
    resolvePcBackupCompanionToken({
      windowToken: typeof window !== 'undefined' ? window.__PCBACKUP_COMPANION_TOKEN__ : null,
      metaToken: readMetaCompanionToken(),
    }) ?? '',
  );
  const [nasTargetPath, setNasTargetPath] = useState<string>(() =>
    executionMode === 'demo' ? '/nas/pool0/u10001/data/Photos' : '',
  );
  const [schedule, setSchedule] = useState<WebdavSchedule>('6h');
  const [folderModalOpen, setFolderModalOpen] = useState<boolean>(false);
  const [jobs, setJobs] = useState<PcBackupJobItem[]>(() =>
    executionMode === 'demo' ? SEED_PC_JOBS : [],
  );
  const [nasDirectories, setNasDirectories] = useState<readonly string[]>(() =>
    executionMode === 'demo' ? DEFAULT_NAS_DIRECTORIES : EMPTY_NAS_DIRECTORIES,
  );
  const [poolReady, setPoolReady] = useState<boolean>(() => executionMode === 'demo');
  const [liveLoaded, setLiveLoaded] = useState<boolean>(false);
  const [loadingStatus, setLoadingStatus] = useState<boolean>(false);
  const [loadingDirectories, setLoadingDirectories] = useState<boolean>(false);
  const [dirLoadError, setDirLoadError] = useState<string | null>(null);
  const dirBrowseSeqRef = useRef(0);
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [bridgeError, setBridgeError] = useState<string | null>(null);

  const fetchLiveStatus = useCallback(
    async (opts?: { signal?: AbortSignal; clearNotice?: boolean }) => {
      if (executionMode !== 'live' || typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('pcbackup');
      if (!ctx) {
        return false;
      }
      setLoadingStatus(true);
      try {
        const res = await workbenchApiGet<{
          ok?: boolean;
          poolReady?: boolean;
          jobs?: PcBackupJobItem[];
          directories?: string[];
        }>(ctx, '/api/status', { signal: opts?.signal });
        if (opts?.signal?.aborted) {
          return false;
        }
        if (!res.ok || !res.data) {
          setNotice(res.error || '读取 PC 备份服务端状态失败');
          return false;
        }
        setLiveLoaded(true);
        setPoolReady(Boolean(res.data.poolReady));
        setJobs(Array.isArray(res.data.jobs) ? res.data.jobs : []);
        const dirs = Array.isArray(res.data.directories) ? res.data.directories : [];
        setNasDirectories(dirs);
        setNasTargetPath((prev) => (prev.trim() ? prev : (dirs[0] ?? '')));
        if (opts?.clearNotice !== false) {
          setNotice(null);
        }
        return true;
      } finally {
        if (!opts?.signal?.aborted) {
          setLoadingStatus(false);
        }
      }
    },
    [executionMode],
  );

  useEffect(() => {
    setJobs(executionMode === 'demo' ? SEED_PC_JOBS : []);
    setNasDirectories(executionMode === 'demo' ? DEFAULT_NAS_DIRECTORIES : EMPTY_NAS_DIRECTORIES);
    setPoolReady(executionMode === 'demo');
    setLiveLoaded(false);
    setNasTargetPath(executionMode === 'demo' ? '/nas/pool0/u10001/data/Photos' : '');
    setLocalPcPath('');
    setSchedule('6h');
    setFolderModalOpen(false);
    setDirLoadError(null);
    setBridgeError(null);
    setNotice(null);
    setMutationBusy(false);
  }, [executionMode]);

  useEffect(() => {
    if (executionMode !== 'live' || typeof window === 'undefined') {
      return;
    }
    const controller = new AbortController();
    void fetchLiveStatus({ signal: controller.signal });
    return () => {
      controller.abort();
    };
  }, [executionMode, fetchLiveStatus]);

  useEffect(() => {
    const handleResize = () => {
      setIsMobileViewport(window.innerWidth < 640);
    };
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, []);

  const step1Mode = resolvePcBackupSourceStepMode(isMobileViewport);

  const handleSelectNativePcFolder = async () => {
    const hasDesktopIpc =
      typeof window !== 'undefined' &&
      typeof window.xiaomiPcBackupBridge?.selectFolder === 'function';
    const bridgeTarget = resolvePcBackupFolderBridgeTarget({
      hasDesktopIpcBridge: hasDesktopIpc,
    });

    try {
      if (bridgeTarget.mode === 'desktop_ipc') {
        if (!window.xiaomiPcBackupBridge?.selectFolder) {
          return;
        }
        const ipcResult = await window.xiaomiPcBackupBridge.selectFolder();
        const outcome = resolvePcBackupFolderBridgeOutcome({
          ok: ipcResult?.ok !== false && ipcResult?.cancelled !== true,
          path: typeof ipcResult?.path === 'string' ? ipcResult.path : null,
          deviceScope: typeof ipcResult?.deviceScope === 'string' ? ipcResult.deviceScope : null,
          bridgeSource: 'native_host',
          cancelled: ipcResult?.cancelled === true,
          errorCode: typeof ipcResult?.errorCode === 'string' ? ipcResult.errorCode : null,
          errorMessage: typeof ipcResult?.error === 'string' ? ipcResult.error : null,
          retryAfterSec: typeof ipcResult?.retryAfterSec === 'number' ? ipcResult.retryAfterSec : null,
        });
        if (outcome.ok) {
          setLocalPcPath(outcome.selectedPath);
          setBridgeError(null);
          setNotice(outcome.notice);
          return;
        }
        if (outcome.cancelled) {
          setBridgeError(null);
          setNotice(outcome.notice);
          return;
        }
        setBridgeError(outcome.error);
        setNotice(null);
        return;
      }

      const resolvedToken = resolvePcBackupCompanionToken({
        inputToken: companionToken,
        windowToken: typeof window !== 'undefined' ? window.__PCBACKUP_COMPANION_TOKEN__ : null,
        metaToken: readMetaCompanionToken(),
      });
      if (!resolvedToken) {
        const missingTokenOutcome = resolvePcBackupFolderBridgeOutcome({
          ok: false,
          path: null,
          bridgeSource: 'local_companion',
          companionToken: null,
        });
        setBridgeError(missingTokenOutcome.error);
        setNotice(null);
        return;
      }

      const res = await fetch(bridgeTarget.endpointUrl, {
        method: 'POST',
        headers: buildPcBackupCompanionRequestHeaders(resolvedToken),
      });
      let payloadOk: boolean | null = null;
      let path: string | null = null;
      let deviceScope: string | null = null;
      let cancelled = false;
      let errorCode: string | null = null;
      let errorMessage: string | null = null;
      let retryAfterSec: number | null = null;
      try {
        const payload = (await res.json()) as {
          ok?: unknown;
          path?: unknown;
          deviceScope?: unknown;
          cancelled?: unknown;
          errorCode?: unknown;
          error?: unknown;
          retryAfterSec?: unknown;
        };
        payloadOk = typeof payload?.ok === 'boolean' ? payload.ok : null;
        path = typeof payload?.path === 'string' ? payload.path : null;
        deviceScope = typeof payload?.deviceScope === 'string' ? payload.deviceScope : null;
        cancelled = payload?.cancelled === true;
        errorCode = typeof payload?.errorCode === 'string' ? payload.errorCode : null;
        errorMessage = typeof payload?.error === 'string' ? payload.error : null;
        retryAfterSec = typeof payload?.retryAfterSec === 'number' ? payload.retryAfterSec : null;
      } catch {
        payloadOk = false;
        path = null;
      }
      const outcome = resolvePcBackupFolderBridgeOutcome({
        ok: res.ok && payloadOk === true,
        path,
        deviceScope,
        bridgeSource: 'local_companion',
        status: res.status,
        companionToken: resolvedToken,
        cancelled,
        errorCode,
        errorMessage,
        retryAfterSec,
      });
      if (outcome.ok) {
        setLocalPcPath(outcome.selectedPath);
        setBridgeError(null);
        setNotice(outcome.notice);
        return;
      }
      if (outcome.cancelled) {
        setBridgeError(null);
        setNotice(outcome.notice);
        return;
      }
      setBridgeError(outcome.error);
      setNotice(null);
    } catch {
      const outcome = resolvePcBackupFolderBridgeOutcome({ ok: false, path: null });
      setBridgeError(outcome.error);
      setNotice(null);
    }
  };

  const handleFillDemoSourcePath = () => {
    if (executionMode !== 'demo') {
      return;
    }
    const samplePath = 'D:\\CreativeWorkspace\\2026_Design_Source';
    setLocalPcPath(samplePath);
    setBridgeError(null);
    setNotice(
      `[演示模拟] 已填充沙箱演练源目录：${samplePath}（非真实本机桥接返回）`,
    );
  };

  const handleCreateJob = async () => {
    if (executionMode !== 'live') {
      const draft = buildPcBackupDraftJob({
        sourcePath: localPcPath,
        nasTargetPath,
        schedule,
        executionMode,
      });
      if (!draft.ok || !draft.job) {
        if (draft.notice) {
          setNotice(draft.notice);
        }
        return;
      }
      setJobs((prev) => [draft.job!, ...prev]);
      setNotice(draft.notice);
      return;
    }

    if (!localPcPath.trim() || !nasTargetPath.trim()) {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      const fallback = buildPcBackupDraftJob({
        sourcePath: localPcPath,
        nasTargetPath,
        schedule,
        executionMode: 'live',
      });
      if (fallback.notice) {
        setNotice(fallback.notice);
      }
      return;
    }

    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; job?: PcBackupJobItem }>(ctx, '/api/jobs', {
        pcName: 'PC-Client',
        sourcePath: localPcPath,
        nasTargetPath,
        schedule,
      });
      if (!res.ok || !res.data?.job) {
        setNotice(res.error || '创建 PC 增量备份任务失败');
        return;
      }
      await fetchLiveStatus({ clearNotice: false });
      setNotice(`已创建 PC 备份任务：${res.data.job.sourcePath} → NAS (${res.data.job.nasTargetPath})`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleJobAction = async (jobId: string, action: 'pause' | 'resume' | 'delete') => {
    if (executionMode !== 'live') {
      const label = action === 'delete' ? '删除备份任务' : action === 'pause' ? '暂停备份任务' : '恢复备份任务';
      setNotice(
        `[演示模拟] 已${label}（仅前端交互沙箱演示，未修改真实 NAS 或云端数据）`,
      );
      if (action === 'delete') {
        setJobs((prev) => prev.filter((j) => j.id !== jobId));
      } else {
        setJobs((prev) =>
          prev.map((j) =>
            j.id === jobId
              ? {
                  ...j,
                  status: action === 'pause' ? 'paused' : 'transferring',
                  lastSyncAt: action === 'pause' ? '已暂停 · 保留分片断点' : '已恢复 · 等待增量扫描',
                }
              : j,
          ),
        );
      }
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/jobs/action', {
        jobId,
        action,
      });
      if (!res.ok) {
        setNotice(res.error || '操作 PC 备份任务失败');
        return;
      }
      await fetchLiveStatus({ clearNotice: false });
      setNotice(
        action === 'delete'
          ? '已删除 PC 备份任务（NAS 数据目录下的已落盘备份文件完整保留）'
          : action === 'pause'
            ? '已暂停任务并保留分片断点'
            : '已恢复 PC 备份任务',
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleBrowseDirectories = async (parentPath?: string) => {
    if (executionMode !== 'live') {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      return;
    }
    const reqSeq = ++dirBrowseSeqRef.current;
    setLoadingDirectories(true);
    setDirLoadError(null);
    try {
      const qs = parentPath ? `?parent=${encodeURIComponent(parentPath)}` : '';
      const res = await workbenchApiGet<{ ok?: boolean; directories?: string[] }>(
        ctx,
        `/api/directories${qs}`,
      );
      if (reqSeq !== dirBrowseSeqRef.current) {
        return;
      }
      if (!res.ok || !res.data) {
        setDirLoadError(res.error || '读取 NAS 目录失败');
        return;
      }
      const fetched = Array.isArray(res.data.directories) ? res.data.directories : [];
      setNasDirectories((prev) => mergeDirectoryOptions(prev, fetched));
    } finally {
      if (reqSeq === dirBrowseSeqRef.current) {
        setLoadingDirectories(false);
      }
    }
  };

  const handleCreateSubfolder = async (parentPath: string, name: string) => {
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      return { ok: false, error: '当前未连接到 PC 备份服务端接口' };
    }
    const res = await workbenchApiPost<{ ok?: boolean; path?: string; directories?: string[] }>(
      ctx,
      '/api/directories/mkdir',
      { parentPath, name },
    );
    if (!res.ok || !res.data?.path) {
      return { ok: false, error: res.error || '新建子目录失败' };
    }
    const createdPath = res.data.path;
    const updatedDirs = Array.isArray(res.data.directories) ? res.data.directories : [];
    const merged = mergeDirectoryOptions(nasDirectories, updatedDirs, {
      preservePaths: [createdPath],
    });
    setNasDirectories((prev) =>
      mergeDirectoryOptions(prev, updatedDirs, { preservePaths: [createdPath] }),
    );
    return { ok: true, path: createdPath, directories: merged };
  };

  return (
    <div className="hg-workbench-stack" data-testid="pcbackup-workbench">
      {notice ? (
        <div className="hg-modal-info-box" role="status" data-testid="pcbackup-notice">
          {notice}
        </div>
      ) : null}

      {bridgeError ? (
        <div
          className="hg-modal-danger-box"
          role="alert"
          data-testid="pcbackup-bridge-error"
        >
          <strong style={{ display: 'block', marginBottom: 4 }}>
            本机文件夹选择桥接失败（未伪造本地路径）
          </strong>
          <span>{bridgeError}</span>
        </div>
      ) : null}

      {/* Step 1-3 Backup Creation Wizard */}
      <section className="hg-dm-panel" data-testid="pcbackup-wizard-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="pc-sync" size={18} />
            </span>
            <div>
              <h3 className="hg-dm-panel-title" data-testid="pcbackup-step1-title">
                {PC_BACKUP_STEP_1_TITLE}
              </h3>
              <p className="hg-dm-panel-kicker">
                明确区分「这台电脑上的源目录」与「小米 NAS 目标存储路径」，杜绝跨端歧义
              </p>
            </div>
          </div>
          <span className="hg-dm-status-pill hg-pill-system">支持断点续传与增量快照</span>
        </div>

        {step1Mode === 'mobile_cross_device_notice' ? (
          <div
            className="hg-modal-info-box"
            data-testid="pcbackup-mobile-guidance-card"
            style={{
              padding: '18px 16px',
            }}
          >
            <strong style={{ display: 'block', marginBottom: 4, color: 'var(--text-primary)' }}>
              跨设备访问提示
            </strong>
            <span>{PC_BACKUP_MOBILE_GUIDANCE_TEXT}</span>
          </div>
        ) : (
          <div className="hg-wb-grid-2" data-testid="pcbackup-desktop-source-picker">
            <div
              className="hg-dropzone-box"
              onDragOver={(e) => e.preventDefault()}
              onDrop={(e) => {
                e.preventDefault();
                if (executionMode !== 'demo') {
                  setBridgeError(
                    '浏览器安全沙箱无法从拖拽事件直接读取本机完整绝对路径；请启动本机 PC 助手桥接或手动输入源目录绝对路径。',
                  );
                  return;
                }
                setLocalPcPath('D:\\DroppedFolder\\ProjectAssets');
                setBridgeError(null);
                setNotice(
                  '[演示模拟] 已通过沙箱拖拽填充示例文件夹：D:\\DroppedFolder\\ProjectAssets',
                );
              }}
              data-testid="pcbackup-dropzone"
            >
              <HyperGlassIcon name="folder-plus" size={26} />
              <div style={{ fontWeight: 700, color: 'var(--text-primary)' }}>
                通过本机 PC 助手桥接选择文件夹
              </div>
              <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                调用本机客户端桥接（127.0.0.1:19303/api/select-folder 或桌面宿主 IPC）唤起这台电脑的原生目录选择器；未连接本机桥接时绝不伪造路径
              </div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, justifyContent: 'center' }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-primary"
                  onClick={handleSelectNativePcFolder}
                  data-testid="pcbackup-select-local-folder-btn"
                >
                  <HyperGlassIcon name="folder" size={15} />
                  <span>选择本机文件夹</span>
                </button>
                {executionMode === 'demo' ? (
                  <button
                    type="button"
                    className="hg-btn"
                    onClick={handleFillDemoSourcePath}
                    data-testid="pcbackup-fill-demo-path-btn"
                  >
                    <span>填充演示源目录（仅沙箱演练）</span>
                  </button>
                ) : null}
              </div>
            </div>

            <div className="hg-workbench-stack" style={{ justifyContent: 'space-between' }}>
              <div>
                <label className="hg-field-label" htmlFor="pcbackup-companion-token-input">
                  本机伴侣配对码 (X-PCBackup-Companion-Token · 浏览器回环桥接鉴权)
                </label>
                <input
                  id="pcbackup-companion-token-input"
                  type="password"
                  className="hg-input hg-tabular-nums"
                  placeholder="在小米桌面客户端内免填；浏览器访问请输入本机托盘伴侣配对码"
                  value={companionToken}
                  onChange={(e) => setCompanionToken(e.target.value)}
                  data-testid="pcbackup-companion-token-input"
                />
              </div>

              <div>
                <label className="hg-field-label" htmlFor="pcbackup-source-input">
                  这台电脑上的源目录路径
                </label>
                <input
                  id="pcbackup-source-input"
                  type="text"
                  className="hg-input hg-tabular-nums"
                  placeholder="请点击左侧「选择本机文件夹」或手动输入本机绝对路径（如 D:\Work）"
                  value={localPcPath}
                  onChange={(e) => {
                    setLocalPcPath(e.target.value);
                    if (e.target.value.trim()) {
                      setBridgeError(null);
                    }
                  }}
                  data-testid="pcbackup-source-input"
                />
              </div>

              <div>
                <label className="hg-field-label" htmlFor="pcbackup-nas-target-input">
                  2 · 选择小米 NAS 目标目录
                </label>
                <div className="hg-folder-new-row">
                  <input
                    id="pcbackup-nas-target-input"
                    type="text"
                    readOnly
                    className="hg-input hg-tabular-nums"
                    value={nasTargetPath}
                  />
                  <button
                    id="pcbackup-choose-nas-btn"
                    type="button"
                    className="hg-btn"
                    onClick={() => {
                      setFolderModalOpen(true);
                      if (executionMode === 'live') {
                        void handleBrowseDirectories();
                      }
                    }}
                    data-testid="pcbackup-choose-nas-btn"
                  >
                    选择目录…
                  </button>
                </div>
              </div>

              <div className="hg-wb-toolbar">
                <AdaptivePicker
                  label="3 · 自动备份计划"
                  sheetTitle="选择自动备份频率"
                  variant="wheel"
                  options={WEBDAV_SCHEDULE_OPTIONS}
                  value={schedule}
                  onChange={setSchedule}
                  testId="pcbackup-schedule-picker"
                />
                <button
                  type="button"
                  className="hg-btn hg-btn-primary"
                  disabled={!localPcPath.trim() || !nasTargetPath.trim() || mutationBusy}
                  onClick={() => void handleCreateJob()}
                  data-testid="pcbackup-create-job-btn"
                >
                  <HyperGlassIcon name="check-circle" size={15} />
                  <span>启动增量备份任务</span>
                </button>
              </div>
            </div>
          </div>
        )}
      </section>

      {/* Active Backup Jobs & Type B Task Completion ProgressBar */}
      <section className="hg-dm-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="storage-pool" size={18} />
            </span>
            <div>
              <h3 className="hg-dm-panel-title">增量备份任务与差异摘要</h3>
              <p className="hg-dm-panel-kicker">
                Type B 任务完成型进度条：传输中与 100% 校验确认阶段保持小米科技蓝，服务端确认完成后转为翡翠绿
              </p>
            </div>
          </div>
          {executionMode === 'live' ? (
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={loadingStatus || mutationBusy}
              onClick={() => void fetchLiveStatus()}
              data-testid="pcbackup-refresh-btn"
            >
              <HyperGlassIcon name="refresh" size={14} className={loadingStatus ? 'hg-spin' : ''} />
              <span>{loadingStatus ? '正在刷新…' : '刷新任务'}</span>
            </button>
          ) : null}
        </div>

        <div className="hg-dm-docker-list" data-testid="pcbackup-jobs-list">
          {jobs.length === 0 ? (
            <div className="hg-modal-info-box" data-testid="pcbackup-live-empty-state">
              {liveLoaded
                ? poolReady
                  ? '已连接 PC 备份服务端 · 当前暂无已创建的备份任务，请在上方填写源目录与目标目录创建。'
                  : '已连接 PC 备份服务端 · 数据存储池暂未就绪（/nas/pool0），挂载就绪后可创建备份任务。'
                : '尚未获取到服务端 PC 增量备份任务快照（真实设备模式下不展示模拟已完成任务）。'}
            </div>
          ) : null}
          {jobs.map((job) => {
            const progress = resolveTaskProgressPresentation(
              job.percent,
              job.serverConfirmedCompleted,
              job.status,
            );
            return (
              <div
                key={job.id}
                className="hg-dm-drive-card"
                data-testid={`pcbackup-job-${job.id}`}
              >
                <div className="hg-dm-drive-head">
                  <div className="hg-dm-drive-title-group">
                    <span className="hg-dm-drive-dev">{job.pcName}</span>
                    <span className="hg-dm-drive-model">{job.sourcePath}</span>
                  </div>
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
                    <span
                      className={`hg-dm-status-pill ${
                        progress.tone === 'success' ? 'hg-pill-ok' : 'hg-pill-system'
                      }`}
                      data-testid={`pcbackup-job-status-${job.id}`}
                    >
                      {progress.statusText}
                    </span>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy}
                      onClick={() =>
                        void handleJobAction(job.id, job.status === 'paused' ? 'resume' : 'pause')
                      }
                      data-testid={`pcbackup-toggle-${job.id}`}
                    >
                      {job.status === 'paused' ? '继续' : '暂停'}
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-danger"
                      disabled={mutationBusy}
                      onClick={() => void handleJobAction(job.id, 'delete')}
                      data-testid={`pcbackup-delete-${job.id}`}
                    >
                      删除
                    </button>
                  </div>
                </div>

                <div className="hg-dm-docker-meta hg-tabular-nums">
                  <span>NAS 目标：{job.nasTargetPath}</span>
                  <span>·</span>
                  <span>计划：{job.scheduleLabel}</span>
                  <span>·</span>
                  <span>已传输：{job.transferredBytesText}</span>
                </div>

                <div className="hg-progress-wrap">
                  <div className="hg-progress-meta hg-tabular-nums">
                    <span>{job.lastSyncAt}</span>
                    <span>{progress.statusText}</span>
                  </div>
                  <div className="hg-progress-track">
                    <div
                      className={`hg-progress-fill ${
                        progress.tone === 'success'
                          ? 'hg-progress-tone-ok'
                          : 'hg-progress-tone-primary'
                      }`}
                      style={{ width: `${progress.widthPercent}%` }}
                    />
                  </div>
                </div>

                <div className="hg-dm-drive-stats hg-tabular-nums">
                  <div className="hg-dm-drive-stat">
                    <span>新增文件</span>
                    <strong>+{job.addedFiles}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>修改文件</span>
                    <strong>~{job.modifiedFiles}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>未变更跳过</span>
                    <strong>{job.unchangedFiles}</strong>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </section>

      {folderModalOpen ? (
        <FolderBrowserModal
          modalId="pcbackup-nas-folder-modal"
          title="选择小米 NAS 备份目标目录"
          storageLabel="小米 NAS 本地存储池"
          directories={nasDirectories}
          initialPath={nasTargetPath}
          triggerElementId="pcbackup-choose-nas-btn"
          executionMode={executionMode}
          loadingDirectories={loadingDirectories}
          loadError={dirLoadError}
          onBrowseDirectory={executionMode === 'live' ? (dir) => void handleBrowseDirectories(dir) : undefined}
          onCreateSubfolder={executionMode === 'live' ? handleCreateSubfolder : undefined}
          onCancel={() => setFolderModalOpen(false)}
          onConfirm={(selected) => {
            setNasTargetPath(selected);
            setFolderModalOpen(false);
          }}
        />
      ) : null}
    </div>
  );
};
