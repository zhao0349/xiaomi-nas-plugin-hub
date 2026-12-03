import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { usePickerPosition } from '../components/usePickerPosition';
import { FolderBrowserModal } from '../components/FolderBrowserModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassModal } from '../components/HyperGlassModal';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';
import {
  buildDefaultLanHttpsNasUrl,
  DEFAULT_NAS_DIRECTORIES,
  EMPTY_NAS_DIRECTORIES,
  formatRemainingPairingSeconds,
  getSelectableDevices,
  getSelectableSourcesForDevice,
  mergeDirectoryOptions,
  PC_BACKUP_BETA_NOTICE,
  PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE,
  type PcBackupCompanionReleaseInfo,
  type PcBackupDeviceItem,
  type PcBackupJobItem,
  resolvePcBackupJobPresentation,
  WEBDAV_SCHEDULE_OPTIONS,
  type WebdavSchedule,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';

export interface PcBackupWorkbenchProps {
  executionMode?: WorkbenchExecutionMode;
}

const SEED_DEVICES: PcBackupDeviceItem[] = [
  {
    deviceId: 'pc-demo-studio',
    deviceName: 'Xiaomi-Book-Pro-16',
    clientVersion: '0.1.0',
    protocolVersion: 1,
    createdAt: 1764200000,
    lastSeenAt: 1764205000,
    online: true,
    revoked: false,
    revokedAt: null,
    authorizedSources: [
      {
        sourceId: 'src-demo-projects',
        displayName: 'StudioProjects',
        displayPath: 'D:\\Workspace\\StudioProjects',
        available: true,
        revoked: false,
      },
      {
        sourceId: 'src-demo-raw',
        displayName: '2026_RAW',
        displayPath: 'D:\\LightroomCatalog\\2026_RAW',
        available: true,
        revoked: false,
      },
    ],
  },
];

const SEED_PC_JOBS: PcBackupJobItem[] = [
  {
    id: 'pc-job-1',
    deviceId: 'pc-demo-studio',
    sourceId: 'src-demo-projects',
    sourceName: 'StudioProjects',
    pcName: 'Xiaomi-Book-Pro-16',
    sourcePath: 'D:\\Workspace\\StudioProjects',
    nasTargetPath: '/nas/pool0/u10001/data/WorkArchive/StudioProjects',
    schedule: '6h',
    scheduleLabel: '每 6 小时增量同步',
    addedFiles: 42,
    modifiedFiles: 18,
    unchangedFiles: 3810,
    transferredBytesText: '1.84 GB / 1.84 GB',
    percent: 100,
    serverConfirmedCompleted: false,
    status: 'confirming',
    phase: 'confirming',
    localPaused: false,
    pendingCommand: null,
    reportSummary: {
      backedUp: 60,
      unchanged: 3810,
      filtered: 4,
      skipped: 1,
      failed: 0,
      issues: [
        {
          path: 'build/cache.del',
          kind: 'skipped',
          reason: '文件名以保留墓碑后缀 .del 结尾，暂不支持直接上传',
        },
      ],
    },
    lastSyncAt: '正在校验远端 SHA-256 并原子提交落盘…',
  },
  {
    id: 'pc-job-2',
    deviceId: 'pc-demo-studio',
    sourceId: 'src-demo-raw',
    sourceName: '2026_RAW',
    pcName: 'Xiaomi-Book-Pro-16',
    sourcePath: 'D:\\LightroomCatalog\\2026_RAW',
    nasTargetPath: '/nas/pool0/u10001/data/Photos/Lightroom_RAW',
    schedule: '24h',
    scheduleLabel: '每 24 小时增量同步',
    addedFiles: 128,
    modifiedFiles: 6,
    unchangedFiles: 12450,
    transferredBytesText: '14.20 GB / 14.20 GB',
    percent: 100,
    serverConfirmedCompleted: true,
    status: 'completed',
    phase: 'completed',
    localPaused: false,
    pendingCommand: null,
    reportSummary: {
      backedUp: 134,
      unchanged: 12450,
      filtered: 2,
      skipped: 0,
      failed: 0,
      issues: [],
    },
    lastSyncAt: '同步完成 · 新增/更新 134 个文件，未变化 12450 个',
  },
];

const SEED_RELEASE_INFO: PcBackupCompanionReleaseInfo = {
  available: false,
  version: '0.1.0',
  protocolVersion: 1,
  arch: 'win-x64',
  packaging: 'pyinstaller-onedir-zip',
  authenticodeSigned: false,
  signatureType: 'project-p256-detached',
  downloadUrl: null,
  sha256: null,
  filename: null,
};

function formatUnixTime(ts: number): string {
  if (!ts || !Number.isFinite(ts)) {
    return '尚未连接';
  }
  try {
    return new Date(ts * 1000).toLocaleString();
  } catch {
    return String(ts);
  }
}

function OpenCompanionLink() {
  const [requested, setRequested] = useState(false);
  return (
    <>
      <a
        className="hg-btn hg-btn-sm"
        href="xmhub-pcbackup://open"
        onClick={() => setRequested(true)}
      >
        <HyperGlassIcon name="open-external" size={14} />
        打开 Windows 伴侣
      </a>
      {requested && (
        <small role="status">
          如有提示，请允许打开伴侣。网页无法确认启动结果。若未弹出窗口，可从解压目录手动启动。
        </small>
      )}
    </>
  );
}

export const PcBackupWorkbench: React.FC<PcBackupWorkbenchProps> = ({
  executionMode = 'live',
}) => {
  const [devices, setDevices] = useState<PcBackupDeviceItem[]>(() =>
    executionMode === 'demo' ? SEED_DEVICES : [],
  );
  const [jobs, setJobs] = useState<PcBackupJobItem[]>(() =>
    executionMode === 'demo' ? SEED_PC_JOBS : [],
  );
  const [nasDirectories, setNasDirectories] = useState<readonly string[]>(() =>
    executionMode === 'demo' ? DEFAULT_NAS_DIRECTORIES : EMPTY_NAS_DIRECTORIES,
  );
  const [poolReady, setPoolReady] = useState<boolean>(() => executionMode === 'demo');
  const [lanTlsCertSha256, setLanTlsCertSha256] = useState<string>(() =>
    executionMode === 'demo' ? 'a'.repeat(64) : '',
  );
  const [lanTlsPort, setLanTlsPort] = useState<number>(18443);
  const [companionRelease, setCompanionRelease] = useState<PcBackupCompanionReleaseInfo>(() =>
    executionMode === 'demo' ? SEED_RELEASE_INFO : SEED_RELEASE_INFO,
  );

  const [selectedDeviceId, setSelectedDeviceId] = useState<string>(() =>
    executionMode === 'demo' ? SEED_DEVICES[0].deviceId : '',
  );
  const [selectedSourceId, setSelectedSourceId] = useState<string>(() =>
    executionMode === 'demo' ? SEED_DEVICES[0].authorizedSources[0].sourceId : '',
  );
  const [nasTargetPath, setNasTargetPath] = useState<string>(() =>
    executionMode === 'demo' ? '/nas/pool0/u10001/data/Photos' : '',
  );
  const [schedule, setSchedule] = useState<WebdavSchedule>('6h');
  const [topbarHeight, setTopbarHeight] = useState(0);
  const maxMenuHeight = 240;
  const schedulePicker = usePickerPosition(maxMenuHeight + topbarHeight);

  const [folderModalOpen, setFolderModalOpen] = useState<boolean>(false);
  const [pairingModalOpen, setPairingModalOpen] = useState<boolean>(false);
  const [pairingNasUrl, setPairingNasUrl] = useState<string>(() =>
    buildDefaultLanHttpsNasUrl(
      typeof window !== 'undefined' ? window.location.href : null,
      18443,
    ),
  );
  const [pairingLabel, setPairingLabel] = useState<string>('');
  const [pairingBundleResult, setPairingBundleResult] = useState<{
    pairingId: string;
    nasUrl: string;
    certSha256: string;
    expiresAt: number;
    pairingBundle: string;
  } | null>(null);
  const [pairingBusy, setPairingBusy] = useState<boolean>(false);
  const [nowSec, setNowSec] = useState<number>(() => Math.floor(Date.now() / 1000));

  const [revokeTargetDevice, setRevokeTargetDevice] = useState<PcBackupDeviceItem | null>(null);
  const [expandedIssuesJobs, setExpandedIssuesJobs] = useState<Record<string, boolean>>({});

  const [liveLoaded, setLiveLoaded] = useState<boolean>(false);
  const [loadingStatus, setLoadingStatus] = useState<boolean>(false);
  const [loadingDirectories, setLoadingDirectories] = useState<boolean>(false);
  const [dirLoadError, setDirLoadError] = useState<string | null>(null);
  const dirBrowseSeqRef = useRef(0);
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const onWindows = typeof navigator !== 'undefined' && (
    /Windows NT/i.test(navigator.userAgent) || /^Win/i.test(navigator.platform)
  );
  const companionDownloadUrl = companionRelease.available ? companionRelease.downloadUrl : null;

  const selectableDevices = useMemo(() => getSelectableDevices(devices), [devices]);
  const selectedDeviceObj = useMemo(
    () => selectableDevices.find((d) => d.deviceId === selectedDeviceId) ?? null,
    [selectableDevices, selectedDeviceId],
  );
  const selectableSources = useMemo(
    () => getSelectableSourcesForDevice(selectedDeviceObj),
    [selectedDeviceObj],
  );

  // Sync device/source selection defaults whenever devices list updates
  useEffect(() => {
    if (selectableDevices.length === 0) {
      setSelectedDeviceId('');
      setSelectedSourceId('');
      return;
    }
    const dev =
      selectableDevices.find((d) => d.deviceId === selectedDeviceId) ?? selectableDevices[0];
    if (dev.deviceId !== selectedDeviceId) {
      setSelectedDeviceId(dev.deviceId);
    }
    const srcs = getSelectableSourcesForDevice(dev);
    if (srcs.length === 0) {
      setSelectedSourceId('');
    } else if (!srcs.some((s) => s.sourceId === selectedSourceId)) {
      setSelectedSourceId(srcs[0].sourceId);
    }
  }, [selectableDevices, selectedDeviceId, selectedSourceId]);

  useEffect(() => {
    if (!pairingModalOpen || !pairingBundleResult) {
      return undefined;
    }
    setNowSec(Math.floor(Date.now() / 1000));
    const timer = window.setInterval(() => {
      setNowSec(Math.floor(Date.now() / 1000));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [pairingModalOpen, pairingBundleResult]);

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
          devices?: PcBackupDeviceItem[];
          lanTlsCertSha256?: string;
          lanTlsPort?: number;
          companionRelease?: PcBackupCompanionReleaseInfo;
          directories?: string[];
        }>(ctx, '/api/status', { signal: opts?.signal });
        if (opts?.signal?.aborted) {
          return false;
        }
        if (!res.ok || !res.data) {
          setActionError(res.error || '读取 PC 备份服务端状态失败');
          return false;
        }
        setLiveLoaded(true);
        setPoolReady(Boolean(res.data.poolReady));
        setJobs(Array.isArray(res.data.jobs) ? res.data.jobs : []);
        setDevices(Array.isArray(res.data.devices) ? res.data.devices : []);
        if (typeof res.data.lanTlsCertSha256 === 'string') {
          setLanTlsCertSha256(res.data.lanTlsCertSha256);
        }
        const tlsPort =
          typeof res.data.lanTlsPort === 'number' && res.data.lanTlsPort > 0
            ? res.data.lanTlsPort
            : 18443;
        setLanTlsPort(tlsPort);
        setPairingNasUrl((prev) =>
          prev.trim()
            ? prev
            : buildDefaultLanHttpsNasUrl(window.location.href, tlsPort),
        );
        if (res.data.companionRelease) {
          setCompanionRelease(res.data.companionRelease);
        }
        const dirs = Array.isArray(res.data.directories) ? res.data.directories : [];
        setNasDirectories(dirs);
        setActionError(null);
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
    const isDemo = executionMode === 'demo';
    setDevices(isDemo ? SEED_DEVICES : []);
    setJobs(isDemo ? SEED_PC_JOBS : []);
    setNasDirectories(isDemo ? DEFAULT_NAS_DIRECTORIES : EMPTY_NAS_DIRECTORIES);
    setPoolReady(isDemo);
    setLanTlsCertSha256(isDemo ? 'a'.repeat(64) : '');
    setLanTlsPort(18443);
    setCompanionRelease(SEED_RELEASE_INFO);
    setSelectedDeviceId(isDemo ? SEED_DEVICES[0].deviceId : '');
    setSelectedSourceId(isDemo ? SEED_DEVICES[0].authorizedSources[0].sourceId : '');
    setNasTargetPath(isDemo ? '/nas/pool0/u10001/data/Photos' : '');
    setSchedule('6h');
    setFolderModalOpen(false);
    setPairingModalOpen(false);
    setPairingBundleResult(null);
    setRevokeTargetDevice(null);
    setLiveLoaded(false);
    setDirLoadError(null);
    setActionError(null);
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

  const handleOpenPairingModal = () => {
    setActionError(null);
    setPairingBundleResult(null);
    setPairingNasUrl(
      buildDefaultLanHttpsNasUrl(
        typeof window !== 'undefined' ? window.location.href : null,
        lanTlsPort,
      ),
    );
    setPairingModalOpen(true);
  };

  const handleGeneratePairing = async () => {
    if (executionMode !== 'live') {
      const expiresAt = Math.floor(Date.now() / 1000) + 600;
      const samplePayload = {
        v: 1,
        nasUrl: pairingNasUrl.trim() || 'https://192.168.31.10:18443',
        certSha256: lanTlsCertSha256 || 'a'.repeat(64),
        pairCode: 'demo-pair-code-only-for-sandbox',
        expiresAt,
      };
      setPairingBundleResult({
        pairingId: 'pair-demo',
        nasUrl: samplePayload.nasUrl,
        certSha256: samplePayload.certSha256,
        expiresAt,
        pairingBundle: `XMHUB-PAIR-V1:${btoa(JSON.stringify(samplePayload)).replace(/=+$/g, '')}`,
      });
      setNotice('[演示模拟] 已生成示例配对串，真实配对请在真实 NAS 设备模式中生成。');
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      setActionError('当前未连接到 PC 备份服务端接口');
      return;
    }
    setPairingBusy(true);
    setActionError(null);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        pairingId?: string;
        nasUrl?: string;
        certSha256?: string;
        expiresAt?: number;
        pairingBundle?: string;
      }>(ctx, '/api/companion/pairings', {
        nasUrl: pairingNasUrl.trim(),
        label: pairingLabel.trim(),
      });
      if (!res.ok || !res.data?.pairingBundle) {
        setActionError(res.error || '生成一次性配对串失败');
        return;
      }
      setPairingBundleResult({
        pairingId: res.data.pairingId || 'pair',
        nasUrl: res.data.nasUrl || pairingNasUrl.trim(),
        certSha256: res.data.certSha256 || lanTlsCertSha256,
        expiresAt: res.data.expiresAt || Math.floor(Date.now() / 1000) + 600,
        pairingBundle: res.data.pairingBundle,
      });
      setNotice('已生成 10 分钟一次性配对串（含 NAS 局域网 HTTPS 证书指纹），请复制粘贴至 Windows 伴侣客户端。');
    } finally {
      setPairingBusy(false);
    }
  };

  const handleCopyPairingBundle = async () => {
    if (!pairingBundleResult?.pairingBundle) {
      return;
    }
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(pairingBundleResult.pairingBundle);
        setNotice('已复制配对串，请在 Windows 伴侣中粘贴并连接。');
        return;
      }
    } catch {
      // fallback hint below
    }
    setNotice('请手动全选下方配对串文本框并复制（当前宿主环境未开放自动剪贴板写入）。');
  };

  const handleConfirmRevokeDevice = async () => {
    if (!revokeTargetDevice) {
      return;
    }
    const target = revokeTargetDevice;
    if (executionMode !== 'live') {
      setDevices((prev) =>
        prev.map((d) =>
          d.deviceId === target.deviceId ? { ...d, revoked: true, online: false } : d,
        ),
      );
      setRevokeTargetDevice(null);
      setNotice(`[演示模拟] 已吊销电脑「${target.deviceName}」授权（已提交的历史 NAS 备份完整保留）`);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      return;
    }
    setMutationBusy(true);
    setActionError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/companion/devices/revoke', {
        deviceId: target.deviceId,
      });
      if (!res.ok) {
        setActionError(res.error || '吊销设备授权失败');
        return;
      }
      setRevokeTargetDevice(null);
      await fetchLiveStatus({ clearNotice: false });
      setNotice(`已吊销电脑「${target.deviceName}」的同步令牌（NAS 已提交的历史备份文件完整保留）`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleCreateJob = async () => {
    const dev = selectedDeviceObj;
    const src = selectableSources.find((s) => s.sourceId === selectedSourceId);
    if (!dev || !src || !nasTargetPath.trim()) {
      return;
    }
    if (executionMode !== 'live') {
      const scheduleOption = WEBDAV_SCHEDULE_OPTIONS.find((o) => o.value === schedule);
      const demoJob: PcBackupJobItem = {
        id: `pc-job-${Date.now()}`,
        deviceId: dev.deviceId,
        sourceId: src.sourceId,
        sourceName: src.displayName,
        pcName: dev.deviceName,
        sourcePath: src.displayPath,
        nasTargetPath,
        schedule,
        scheduleLabel: `${scheduleOption?.label ?? '每 6 小时'}增量同步`,
        addedFiles: 0,
        modifiedFiles: 0,
        unchangedFiles: 0,
        transferredBytesText: '0 B / 0 B',
        percent: 0,
        serverConfirmedCompleted: false,
        status: 'transferring',
        phase: 'queued',
        lastSyncAt: '[演示模拟] 已创建任务 · 等待 Windows 伴侣扫描',
      };
      setJobs((prev) => [demoJob, ...prev]);
      setNotice(`[演示模拟] 已创建单向增量备份任务：${dev.deviceName} (${src.displayPath}) → NAS (${nasTargetPath})`);
      return;
    }

    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      setActionError('后端接口上下文不可用，请刷新页面后重试。');
      return;
    }
    setMutationBusy(true);
    setActionError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; job?: PcBackupJobItem }>(ctx, '/api/jobs', {
        deviceId: dev.deviceId,
        sourceId: src.sourceId,
        nasTargetPath,
        schedule,
      });
      if (!res.ok || !res.data?.job) {
        setActionError(res.error || '创建 PC 增量备份任务失败');
        return;
      }
      await fetchLiveStatus({ clearNotice: false });
      setNotice(
        `已创建 PC 备份任务：${res.data.job.pcName} · ${res.data.job.sourcePath} → NAS (${res.data.job.nasTargetPath})`,
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleJobAction = async (
    jobId: string,
    action: 'trigger' | 'full_verify' | 'pause' | 'resume' | 'delete',
  ) => {
    if (executionMode !== 'live') {
      if (action === 'delete') {
        setJobs((prev) => prev.filter((j) => j.id !== jobId));
        setNotice('[演示模拟] 已删除任务（NAS 数据目录下的历史备份文件完整保留）');
      } else if (action === 'trigger' || action === 'full_verify') {
        setJobs((prev) =>
          prev.map((j) =>
            j.id === jobId
              ? {
                  ...j,
                  pendingCommand: {
                    id: `cmd-demo-${Date.now()}`,
                    type: action,
                    requestedAt: Math.floor(Date.now() / 1000),
                    status: 'dispatched',
                  },
                  lastSyncAt:
                    action === 'full_verify'
                      ? '[演示模拟] 已下发完整校验指令 · 等待伴侣确认'
                      : '[演示模拟] 已下发立即备份指令 · 等待伴侣确认',
                }
              : j,
          ),
        );
        setNotice('[演示模拟] 已记录同步指令（非真实 NAS 写入）');
      } else {
        setJobs((prev) =>
          prev.map((j) =>
            j.id === jobId
              ? {
                  ...j,
                  status: action === 'pause' ? 'paused' : 'transferring',
                  phase: action === 'pause' ? 'paused' : 'queued',
                  lastSyncAt: action === 'pause' ? '已在 NAS 端暂停 · 保留断点' : '已恢复 · 等待伴侣扫描',
                }
              : j,
          ),
        );
        setNotice(`[演示模拟] 已${action === 'pause' ? '暂停' : '恢复'}备份任务`);
      }
      return;
    }

    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      return;
    }
    setMutationBusy(true);
    setActionError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/jobs/action', {
        jobId,
        action,
      });
      if (!res.ok) {
        setActionError(res.error || '操作 PC 备份任务失败');
        return;
      }
      await fetchLiveStatus({ clearNotice: false });
      const msgMap: Record<typeof action, string> = {
        trigger: '已向 Windows 伴侣下发立即增量备份指令（具体执行进度由伴侣回传）',
        full_verify: '已下发完整哈希校验扫描指令（将忽略本地缓存重新核验文件摘要）',
        pause: '已在 NAS 端暂停任务并保留分片断点',
        resume: '已恢复 PC 备份任务调度',
        delete: '已删除 PC 备份任务（NAS 数据目录下的已落盘备份文件完整保留）',
      };
      setNotice(msgMap[action]);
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
      <div className="hg-modal-info-box" role="status" data-testid="pcbackup-wip-banner">
        {PC_BACKUP_BETA_NOTICE}
      </div>

      {notice ? (
        <div className="hg-modal-info-box" role="status" data-testid="pcbackup-notice">
          {notice}
        </div>
      ) : null}

      {actionError ? (
        <div className="hg-modal-danger-box" role="alert" data-testid="pcbackup-action-error">
          {actionError}
        </div>
      ) : null}

      {/* Panel 1: Paired Windows Companion Devices & Release Guidance */}
      <section className="hg-dm-panel" data-testid="pcbackup-devices-panel">
        <div className="hg-dm-panel-head" style={{ flexWrap: 'wrap', gap: 8 }}>
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="shield-check" size={18} />
            </span>
            <div>
              <h3 className="hg-dm-panel-title">已配对 Windows 伴侣设备</h3>
            </div>
          </div>
          <div className="hg-wb-actions" style={{ minWidth: 0, maxWidth: '100%', flex: '0 1 auto' }}>
            <button
              id="pcbackup-open-pairing-btn"
              type="button"
              className="hg-btn hg-btn-primary hg-btn-sm"
              onClick={handleOpenPairingModal}
              data-testid="pcbackup-open-pairing-btn"
            >
              <HyperGlassIcon name="plus" size={14} />
              <span>生成配对串</span>
            </button>
            {executionMode === 'live' ? (
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={loadingStatus || mutationBusy}
                onClick={() => void fetchLiveStatus()}
                data-testid="pcbackup-refresh-btn"
              >
                <HyperGlassIcon name="refresh" size={14} className={loadingStatus ? 'hg-spin' : ''} />
                <span>{loadingStatus ? '刷新中…' : '刷新'}</span>
              </button>
            ) : null}
          </div>
        </div>

        <div
          className="hg-modal-info-box"
          data-testid="pcbackup-companion-release-box"
          style={{ minWidth: 0, overflowWrap: 'anywhere', wordBreak: 'break-word' }}
        >
          <div style={{ display: 'grid', gap: 8, minWidth: 0 }}>
            <strong>Windows 备份伴侣</strong>
            <span>首次使用，请在要备份的 Windows 电脑上解压便携包并运行 <code>xiaomi-pcbackup-companion.exe</code>。0.2.0 起，首次运行后即可从该电脑的网页打开伴侣。</span>
            {(onWindows || companionDownloadUrl) && (
              <div className="hg-wb-actions">
                {onWindows && <OpenCompanionLink />}
                {companionDownloadUrl && (
                  <a
                    className="hg-btn hg-btn-sm"
                    href={companionDownloadUrl}
                    target="_blank"
                    rel="noopener noreferrer"
                    title={companionRelease.filename || undefined}
                  >
                    <HyperGlassIcon name="download-install" size={14} />
                    下载 Windows 便携包
                  </a>
                )}
              </div>
            )}
            {companionDownloadUrl ? (
              <small>
                版本 {companionRelease.version}（{companionRelease.arch}）· 项目 P-256 签名，未作 Authenticode 签名 · SHA-256：<code>{companionRelease.sha256}</code>
              </small>
            ) : (
              <small>
                当前 NAS 未提供下载。请从项目 Release 获取对应版本的 Windows x64 便携包（测试包见 CI 产物），核对签名和 ZIP 摘要后再运行。
              </small>
            )}
          </div>
        </div>

        <div className="hg-dm-docker-list" data-testid="pcbackup-devices-list">
          {devices.length === 0 ? (
            <div className="hg-dm-empty-box" data-testid="pcbackup-no-devices">
              暂未配对任何 Windows 电脑。请先点击右上角「生成配对串」，并在 Windows 伴侣客户端中粘贴配对并授权要备份的本机目录。
            </div>
          ) : (
            devices.map((dev) => {
              const sources = Array.isArray(dev.authorizedSources) ? dev.authorizedSources : [];
              return (
                <div
                  key={dev.deviceId}
                  className="hg-dm-drive-card"
                  data-testid={`pcbackup-device-${dev.deviceId}`}
                >
                  <div className="hg-dm-drive-head" style={{ flexWrap: 'wrap' }}>
                    <div className="hg-dm-drive-title-group" style={{ flex: '1 1 200px', minWidth: 0 }}>
                      <span className="hg-dm-drive-dev">{dev.deviceName}</span>
                      <span className="hg-dm-drive-meta">
                        {dev.deviceId} · v{dev.clientVersion}
                      </span>
                    </div>
                    <div className="hg-wb-actions" style={{ minWidth: 0, maxWidth: '100%', flex: '0 1 auto' }}>
                      <span
                        className={`hg-dm-status-pill ${
                          dev.revoked
                            ? 'hg-pill-danger'
                            : dev.online
                              ? 'hg-pill-ok'
                              : 'hg-pill-neutral'
                        }`}
                      >
                        {dev.revoked ? '已吊销' : dev.online ? '在线' : '离线'}
                      </span>
                      {!dev.revoked ? (
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                          disabled={mutationBusy}
                          onClick={() => setRevokeTargetDevice(dev)}
                          data-testid={`pcbackup-revoke-device-${dev.deviceId}`}
                        >
                          吊销授权
                        </button>
                      ) : null}
                    </div>
                  </div>

                  <div className="hg-dm-drive-meta">
                    <span>最近心跳：{formatUnixTime(dev.lastSeenAt)}</span>
                    <span>·</span>
                    <span>本机已授权目录：{sources.filter((s) => !s.revoked).length} 个</span>
                  </div>

                  {sources.length > 0 ? (
                    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                      {sources.map((src) => (
                        <div
                          key={src.sourceId}
                          className="hg-route-summary-box"
                          style={{ padding: '8px 10px' }}
                        >
                          <div className="hg-route-summary-row" style={{ flexWrap: 'wrap' }}>
                            <strong>{src.displayName}</strong>
                            <span
                              className={`hg-dm-status-pill ${
                                src.revoked
                                  ? 'hg-pill-danger'
                                  : src.available
                                    ? 'hg-pill-ok'
                                    : 'hg-pill-warn'
                              }`}
                            >
                              {src.revoked ? '本机已撤销' : src.available ? '已就绪' : '磁盘/目录不可用'}
                            </span>
                          </div>
                          <span
                            className="hg-info-code"
                            style={{ textAlign: 'left', overflowWrap: 'anywhere', wordBreak: 'break-all' }}
                          >
                            {src.displayPath} ({src.sourceId})
                          </span>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                      该电脑尚未上报已授权的本机目录，请先在 Windows 伴侣中添加文件夹，再创建任务。
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      </section>

      {/* Panel 2: Cross-Client Backup Job Creation Wizard */}
      <section className="hg-dm-panel" data-testid="pcbackup-wizard-panel"
        style={schedulePicker.open ? { zIndex: 1 } : undefined}>
        <div className="hg-dm-panel-head" style={{ flexWrap: 'wrap', gap: 8 }}>
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="pc-sync" size={18} />
            </span>
            <div>
              <h3 className="hg-dm-panel-title">新建单向增量备份任务</h3>
            </div>
          </div>
          <span className="hg-dm-status-pill hg-pill-system">测试版</span>
        </div>

        <div className="hg-wb-grid-2">
          <div style={{ minWidth: 0 }}>
            <label className="hg-field-label" htmlFor="pcbackup-device-select">
              1 · 选择已配对 Windows 电脑
            </label>
            <select
              id="pcbackup-device-select"
              className="hg-input"
              style={{ minWidth: 0, maxWidth: '100%' }}
              value={selectedDeviceId}
              disabled={selectableDevices.length === 0}
              onChange={(e) => setSelectedDeviceId(e.target.value)}
              data-testid="pcbackup-device-select"
            >
              {selectableDevices.length === 0 ? (
                <option value="">暂无可用已配对设备（请先完成配对）</option>
              ) : (
                selectableDevices.map((dev) => (
                  <option key={dev.deviceId} value={dev.deviceId}>
                    {dev.deviceName} ({dev.deviceId}){dev.online ? ' · 在线' : ' · 离线'}
                  </option>
                ))
              )}
            </select>
          </div>

          <div style={{ minWidth: 0 }}>
            <label className="hg-field-label" htmlFor="pcbackup-source-select">
              2 · 选择该电脑在本机已授权的目录
            </label>
            <select
              id="pcbackup-source-select"
              className="hg-input"
              style={{ minWidth: 0, maxWidth: '100%' }}
              value={selectedSourceId}
              disabled={selectableSources.length === 0}
              onChange={(e) => setSelectedSourceId(e.target.value)}
              data-testid="pcbackup-source-select"
            >
              {selectableSources.length === 0 ? (
                <option value="">该设备暂无本机已授权目录</option>
              ) : (
                selectableSources.map((src) => (
                  <option key={src.sourceId} value={src.sourceId}>
                    {src.displayName} — {src.displayPath}
                  </option>
                ))
              )}
            </select>
          </div>
        </div>

        <div style={{ minWidth: 0 }}>
          <label className="hg-field-label" htmlFor="pcbackup-nas-target-input">
            3 · 选择小米 NAS 目标目录（仅支持写入 /nas/pool0 数据池，与其他任务目录隔离）
          </label>
          <div className="hg-folder-new-row">
            <input
              id="pcbackup-nas-target-input"
              type="text"
              readOnly
              className="hg-input hg-tabular-nums"
              style={{ flex: '1 1 0', minWidth: 0 }}
              value={nasTargetPath}
              placeholder="请点击右侧选择 NAS 目标备份目录"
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
              <HyperGlassIcon name="folder" size={14} />
              <span>选择目录…</span>
            </button>
          </div>
        </div>

        <div className="hg-wb-toolbar">
          <div ref={schedulePicker.anchor}>
            <AdaptivePicker
              label="4 · 自动备份计划"
              sheetTitle="选择自动备份频率"
              variant="wheel"
              options={WEBDAV_SCHEDULE_OPTIONS}
              value={schedule}
              onChange={setSchedule}
              onOpen={(event, mobile) => {
                if (mobile) return;
                const shell = event.currentTarget.closest('.hg-app-shell');
                setTopbarHeight(shell?.querySelector<HTMLElement>('.hg-topbar')?.offsetHeight ?? 0);
                schedulePicker.show(event);
              }}
              onClose={schedulePicker.hide}
              desktopPosition={{ ...schedulePicker, availableHeight: Math.max(0, Math.min(maxMenuHeight,
                schedulePicker.availableHeight - (schedulePicker.flip ? topbarHeight : 0))) }}
              testId="pcbackup-schedule-picker"
            />
          </div>
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={!selectedDeviceId || !selectedSourceId || !nasTargetPath.trim() || mutationBusy}
            onClick={() => void handleCreateJob()}
            data-testid="pcbackup-create-job-btn"
          >
            <HyperGlassIcon name="check-circle" size={15} />
            <span>创建增量备份任务</span>
          </button>
        </div>
      </section>

      {/* Panel 3: Active Backup Jobs, Progress & Recovery Guidance */}
      <section className="hg-dm-panel" data-testid="pcbackup-jobs-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="storage-pool" size={18} />
            </span>
            <div>
              <h3 className="hg-dm-panel-title">增量备份任务与恢复指引</h3>
            </div>
          </div>
        </div>

        <div className="hg-modal-info-box" data-testid="pcbackup-recovery-note">
          {PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE}
        </div>

        <div className="hg-dm-docker-list" data-testid="pcbackup-jobs-list">
          {jobs.length === 0 ? (
            <div className="hg-modal-info-box" data-testid="pcbackup-live-empty-state">
              {liveLoaded
                ? poolReady
                  ? '已连接 PC 备份服务端 · 当前暂无备份任务，请先配对电脑并授权本机目录后在上方创建。'
                  : '已连接 PC 备份服务端 · 数据存储池暂未就绪（/nas/pool0），挂载就绪后可创建备份任务。'
                : '尚未获取到 PC 增量备份任务列表，请刷新重试。'}
            </div>
          ) : null}

          {jobs.map((job) => {
            const presentation = resolvePcBackupJobPresentation(job);
            const { progress } = presentation;
            const summary = job.reportSummary;
            const issues = summary?.issues ?? [];
            const issuesExpanded = Boolean(expandedIssuesJobs[job.id]);
            const canPauseResume = !job.deviceRevoked;
            return (
              <div
                key={job.id}
                className="hg-dm-drive-card"
                data-testid={`pcbackup-job-${job.id}`}
              >
                <div className="hg-dm-drive-head" style={{ flexWrap: 'wrap' }}>
                  <div className="hg-dm-drive-title-group" style={{ flex: '1 1 220px', minWidth: 0 }}>
                    <span className="hg-dm-drive-dev">{job.pcName}</span>
                    <span className="hg-dm-drive-model" title={job.sourcePath}>
                      {job.sourceName ? `${job.sourceName} (${job.sourcePath})` : job.sourcePath}
                    </span>
                  </div>
                  <div className="hg-wb-actions" style={{ minWidth: 0, maxWidth: '100%', flex: '0 1 auto' }}>
                    <span
                      className={`hg-dm-status-pill ${
                        presentation.badgeTone === 'success'
                          ? 'hg-pill-ok'
                          : presentation.badgeTone === 'warning'
                            ? 'hg-pill-warn'
                            : presentation.badgeTone === 'danger'
                              ? 'hg-pill-danger'
                              : presentation.badgeTone === 'neutral'
                                ? 'hg-pill-neutral'
                                : 'hg-pill-system'
                      }`}
                      data-testid={`pcbackup-job-status-${job.id}`}
                    >
                      {presentation.badgeLabel}
                    </span>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy || job.status === 'paused' || Boolean(job.deviceRevoked)}
                      onClick={() => void handleJobAction(job.id, 'trigger')}
                      data-testid={`pcbackup-trigger-${job.id}`}
                    >
                      立即备份
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy || job.status === 'paused' || Boolean(job.deviceRevoked)}
                      onClick={() => void handleJobAction(job.id, 'full_verify')}
                      data-testid={`pcbackup-verify-${job.id}`}
                    >
                      完整校验
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy || !canPauseResume}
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

                <div className="hg-dm-docker-meta hg-tabular-nums" style={{ overflowWrap: 'anywhere' }}>
                  <span>NAS 目标：{job.nasTargetPath}</span>
                  <span>·</span>
                  <span>计划：{job.scheduleLabel}</span>
                  <span>·</span>
                  <span>已传输：{job.transferredBytesText}</span>
                </div>

                {job.pendingCommand && job.pendingCommand.status === 'dispatched' ? (
                  <div style={{ fontSize: 12, color: 'var(--status-system-text)' }}>
                    指令待执行：{job.pendingCommand.type === 'full_verify' ? '完整哈希校验' : '立即增量备份'}
                    （等待伴侣下一次心跳/调度确认）
                  </div>
                ) : null}

                <div className="hg-progress-wrap">
                  <div className="hg-progress-meta hg-tabular-nums">
                    <span style={{ overflowWrap: 'anywhere' }}>{job.lastSyncAt}</span>
                    <span>{progress.statusText}</span>
                  </div>
                  <div className="hg-progress-track">
                    <div
                      className={`hg-progress-fill ${
                        progress.tone === 'success'
                          ? 'hg-progress-tone-ok'
                          : progress.tone === 'warning'
                            ? 'hg-progress-tone-warn'
                            : progress.tone === 'danger' ? 'hg-progress-tone-danger' : 'hg-progress-tone-primary'
                      }`}
                      style={{ width: `${progress.widthPercent}%` }}
                    />
                  </div>
                </div>

                <div className="hg-dm-drive-stats hg-tabular-nums">
                  <div className="hg-dm-drive-stat">
                    <span>新增/更新</span>
                    <strong>{summary ? summary.backedUp : job.addedFiles + job.modifiedFiles}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>未变化</span>
                    <strong>{summary ? summary.unchanged : job.unchangedFiles}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>规则过滤</span>
                    <strong>{summary ? summary.filtered : 0}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>跳过异常</span>
                    <strong>{summary ? summary.skipped : 0}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>失败条目</span>
                    <strong>{summary ? summary.failed : 0}</strong>
                  </div>
                </div>

                {issues.length > 0 ? (
                  <div>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      onClick={() =>
                        setExpandedIssuesJobs((prev) => ({
                          ...prev,
                          [job.id]: !prev[job.id],
                        }))
                      }
                      data-testid={`pcbackup-issues-toggle-${job.id}`}
                    >
                      {issuesExpanded ? `收起明细 (${issues.length})` : `查看跳过/失败明细 (${issues.length})`}
                    </button>
                    {issuesExpanded ? (
                      <div className="hg-completed-path-list" style={{ marginTop: 8, overflowWrap: 'anywhere' }}>
                        {issues.map((it, idx) => (
                          <div key={`${job.id}-issue-${idx}`}>
                            [{it.kind}] {it.path} — {it.reason}
                          </div>
                        ))}
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </div>
            );
          })}
        </div>
      </section>

      {/* Pairing Bundle Modal */}
      <HyperGlassModal
        isOpen={pairingModalOpen}
        modalId="pcbackup-pairing-modal"
        title="配对新的 Windows 电脑伴侣"
        subtitle="生成包含 TLS 证书指纹的 10 分钟一次性配对串"
        size="wide"
        triggerElementId="pcbackup-open-pairing-btn"
        backdropTestId="pcbackup-pairing-backdrop"
        dialogTestId="pcbackup-pairing-dialog"
        onClose={() => setPairingModalOpen(false)}
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" onClick={onRequestClose}>
              关闭
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={pairingBusy || !pairingNasUrl.trim()}
              onClick={() => void handleGeneratePairing()}
              data-testid="pcbackup-generate-pairing-btn"
            >
              <span>{pairingBusy ? '正在生成…' : '生成 10 分钟一次性配对串'}</span>
            </button>
          </>
        )}
      >
        <div className="hg-workbench-stack">
          <div className="hg-plugin-info-list">
            <div className="hg-plugin-info-row" style={{ flexWrap: 'wrap' }}>
              <span>NAS 局域网 HTTPS 证书 SHA-256 指纹</span>
              <strong
                className="hg-info-code"
                style={{ overflowWrap: 'anywhere', wordBreak: 'break-all' }}
                data-testid="pcbackup-lan-cert-fp"
              >
                {lanTlsCertSha256 || '未检测到局域网 HTTPS 证书指纹'}
              </strong>
            </div>
          </div>

          <div>
            <label className="hg-field-label" htmlFor="pcbackup-pairing-nas-url">
              电脑访问 NAS 的局域网 HTTPS 地址（仅允许 https://）
            </label>
            <input
              id="pcbackup-pairing-nas-url"
              type="text"
              className="hg-input hg-tabular-nums"
              value={pairingNasUrl}
              onChange={(e) => setPairingNasUrl(e.target.value)}
              placeholder={`例如 https://192.168.31.10:${lanTlsPort}`}
              data-testid="pcbackup-pairing-nas-url"
            />
          </div>

          <div>
            <label className="hg-field-label" htmlFor="pcbackup-pairing-label">
              备注名称（可选，如「书房工作机」）
            </label>
            <input
              id="pcbackup-pairing-label"
              type="text"
              className="hg-input"
              value={pairingLabel}
              onChange={(e) => setPairingLabel(e.target.value)}
              placeholder="可选配对备注"
              data-testid="pcbackup-pairing-label"
            />
          </div>

          {pairingBundleResult ? (
            <div className="hg-route-summary-box" data-testid="pcbackup-pairing-result">
              <div className="hg-route-summary-row" style={{ flexWrap: 'wrap' }}>
                <strong>一次性配对串（单次兑换后立即失效）</strong>
                <span className="hg-dm-status-pill hg-pill-system hg-tabular-nums">
                  剩余有效期：{formatRemainingPairingSeconds(pairingBundleResult.expiresAt, nowSec)}
                </span>
              </div>
              <label className="hg-field-label" htmlFor="pcbackup-pairing-bundle-text">
                复制下方完整字符串并粘贴至 Windows 伴侣客户端：
              </label>
              <textarea
                id="pcbackup-pairing-bundle-text"
                readOnly
                rows={4}
                className="hg-recessed-code"
                style={{ minHeight: 88, overflowWrap: 'anywhere', wordBreak: 'break-all' }}
                value={pairingBundleResult.pairingBundle}
                data-testid="pcbackup-pairing-bundle-text"
              />
              <div className="hg-wb-actions">
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-primary"
                  onClick={() => void handleCopyPairingBundle()}
                  data-testid="pcbackup-copy-pairing-btn"
                >
                  <HyperGlassIcon name="copy" size={14} />
                  <span>复制配对串</span>
                </button>
                {onWindows && <OpenCompanionLink />}
              </div>
            </div>
          ) : (
            <div className="hg-modal-info-box">
              操作步骤：1. 点击下方生成配对串 → 2. 在 Windows 解压启动伴侣并粘贴配对 → 3. 在伴侣端授权本机文件夹后回到此页创建任务。
            </div>
          )}
        </div>
      </HyperGlassModal>

      {/* Device Revocation Confirmation Modal */}
      <HyperGlassModal
        isOpen={Boolean(revokeTargetDevice)}
        modalId="pcbackup-revoke-device-modal"
        title="吊销 Windows 电脑同步授权"
        subtitle={revokeTargetDevice ? `${revokeTargetDevice.deviceName} (${revokeTargetDevice.deviceId})` : undefined}
        dialogTestId="pcbackup-revoke-device-dialog"
        onClose={() => {
          if (!mutationBusy) {
            setRevokeTargetDevice(null);
          }
        }}
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-danger"
              disabled={mutationBusy}
              onClick={() => void handleConfirmRevokeDevice()}
              data-testid="pcbackup-confirm-revoke-device-btn"
            >
              {mutationBusy ? '正在吊销…' : '确认吊销此设备'}
            </button>
          </>
        )}
      >
        <div className="hg-modal-danger-box">
          吊销后，该 Windows 电脑持有的设备令牌与进行中的未提交会话将立即失效，后续同步请求将被 NAS 拒绝；
          <strong>已经提交写入到 NAS 存储池的历史备份文件将完整保留，不会被删除。</strong>
        </div>
      </HyperGlassModal>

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
