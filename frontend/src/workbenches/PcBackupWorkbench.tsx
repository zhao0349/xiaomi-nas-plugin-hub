import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { ConfirmActionModal, useConfirmAction } from '../components/ConfirmActionModal';
import {
  getActiveElementInRoot,
  resolveNeighborItemIds,
  scheduleFocusAfterRemoval,
} from '../components/useModalKeyboardFocus';
import { usePickerPosition } from '../components/usePickerPosition';
import { FolderBrowserModal } from '../components/FolderBrowserModal';
import { HyperGlassCheckbox } from '../components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { HyperGlassNumberInput } from '../components/HyperGlassNumberInput';
import { HyperGlassTextarea } from '../components/HyperGlassTextarea';
import { ProgressBar } from '../components/ProgressBar';
import { TransferRouteSummary } from '../components/TransferRouteSummary';
import { WorkbenchListState } from '../components/WorkbenchListState';
import { useToast } from '../components/NotificationCenterProvider';
import { copyTextToClipboard } from '../lib/clipboard';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../lib/useFormValidation';
import { useVisibilityPolling } from '../lib/visibilityPolling';
import { validateHttpsUrl } from '../utils/formValidators';
import {
  buildEndpointUrl,
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';
import {
  buildDefaultLanHttpsNasUrl,
  buildPcBackupDeviceDisplayLabels,
  DEFAULT_PCBACKUP_RETENTION_POLICY,
  formatPcBackupRetentionLabel,
  formatRemainingPairingSeconds,
  getSelectableDevices,
  getSelectableSourcesForDevice,
  PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE,
  PCBACKUP_RETENTION_MODE_OPTIONS,
  type PcBackupBrowseEntry,
  type PcBackupCompanionReleaseInfo,
  type PcBackupDeviceItem,
  type PcBackupFileVersionsResponse,
  type PcBackupJobItem,
  type PcBackupRetentionMode,
  type PcBackupRetentionPolicy,
  resolvePcBackupJobPresentation,
} from './pcbackup/model';
import {
  EMPTY_NAS_DIRECTORIES,
  mergeDirectoryOptions,
  type AdaptivePickerOption,
} from '../lib/pluginWorkbenches';
import { WEBDAV_SCHEDULE_OPTIONS, type WebdavSchedule } from './webdav/model';

export const PCBACKUP_JOB_POLL_INTERVAL_MS = 3000;

export function hasActivePcBackupJobs(
  jobs: ReadonlyArray<{
    status?: string;
    phase?: string;
    pendingCommand?: { status?: string } | null;
  }>,
): boolean {
  return jobs.some((job) => {
    if (job.status === 'transferring' || job.status === 'confirming') {
      return true;
    }
    if (
      job.phase === 'scanning' ||
      job.phase === 'hashing' ||
      job.phase === 'planning' ||
      job.phase === 'transferring' ||
      job.phase === 'retrying' ||
      job.phase === 'resuming' ||
      job.phase === 'confirming'
    ) {
      return true;
    }
    const cmdStatus = job.pendingCommand?.status;
    return cmdStatus === 'dispatched' || cmdStatus === 'acknowledged' || cmdStatus === 'running';
  });
}

const DEFAULT_RELEASE_INFO: PcBackupCompanionReleaseInfo = {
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

function formatBytesHuman(bytes: number): string {
  const safe = Number.isFinite(bytes) && bytes > 0 ? bytes : 0;
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let val = safe;
  let idx = 0;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx += 1;
  }
  return idx === 0 ? `${Math.round(val)} B` : `${val.toFixed(2)} ${units[idx]}`;
}

function formatVersionReason(reason: string): string {
  if (reason === 'deleted') return '删除前保留';
  if (reason === 'pre_restore') return '恢复前保留';
  return '修改前保留';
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

export const PcBackupWorkbench: React.FC = () => {
  const confirmAction = useConfirmAction();
  const [devices, setDevices] = useState<PcBackupDeviceItem[]>([]);
  const [jobs, setJobs] = useState<PcBackupJobItem[]>([]);
  const [nasDirectories, setNasDirectories] = useState<readonly string[]>(EMPTY_NAS_DIRECTORIES);
  const [poolReady, setPoolReady] = useState<boolean>(false);
  const [lanTlsCertSha256, setLanTlsCertSha256] = useState<string>('');
  const [lanTlsPort, setLanTlsPort] = useState<number>(18443);
  const [companionRelease, setCompanionRelease] = useState<PcBackupCompanionReleaseInfo>(DEFAULT_RELEASE_INFO);

  const [selectedDeviceId, setSelectedDeviceId] = useState<string>('');
  const [selectedSourceId, setSelectedSourceId] = useState<string>('');
  const [nasTargetPath, setNasTargetPath] = useState<string>('');
  const [schedule, setSchedule] = useState<WebdavSchedule>('6h');
  const [retentionMode, setRetentionMode] = useState<PcBackupRetentionMode>(
    DEFAULT_PCBACKUP_RETENTION_POLICY.mode,
  );
  const [retentionMaxVersions, setRetentionMaxVersions] = useState<number>(
    DEFAULT_PCBACKUP_RETENTION_POLICY.maxVersions,
  );
  const [retentionDays, setRetentionDays] = useState<number>(
    DEFAULT_PCBACKUP_RETENTION_POLICY.retentionDays,
  );
  const [topbarHeight, setTopbarHeight] = useState(0);
  const maxMenuHeight = 240;
  const schedulePicker = usePickerPosition(maxMenuHeight + topbarHeight);

  // Retention edit modal state
  const [retentionEditJob, setRetentionEditJob] = useState<PcBackupJobItem | null>(null);
  const [editRetentionMode, setEditRetentionMode] = useState<PcBackupRetentionMode>('off');
  const [editRetentionMaxVersions, setEditRetentionMaxVersions] = useState<number>(10);
  const [editRetentionDays, setEditRetentionDays] = useState<number>(30);
  const [retentionModalBusy, setRetentionModalBusy] = useState<boolean>(false);
  const [retentionModalError, setRetentionModalError] = useState<string | null>(null);

  // Web Restore Browser modal state
  const [restoreJob, setRestoreJob] = useState<PcBackupJobItem | null>(null);
  const [browsePath, setBrowsePath] = useState<string>('');
  const [includeDeleted, setIncludeDeleted] = useState<boolean>(false);
  const [browseEntries, setBrowseEntries] = useState<PcBackupBrowseEntry[]>([]);
  const [browseLoading, setBrowseLoading] = useState<boolean>(false);
  const [browseError, setBrowseError] = useState<string | null>(null);
  const [selectedFileRelPath, setSelectedFileRelPath] = useState<string | null>(null);
  const [versionsData, setVersionsData] = useState<PcBackupFileVersionsResponse | null>(null);
  const [versionsLoading, setVersionsLoading] = useState<boolean>(false);
  const [restoreBusy, setRestoreBusy] = useState<boolean>(false);
  const [restoreActionError, setRestoreActionError] = useState<string | null>(null);
  const [customRestoreRequest, setCustomRestoreRequest] = useState<{
    relPath: string;
    versionId: string | null;
  } | null>(null);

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
    deadlineSec: number;
    pairingBundle: string;
  } | null>(null);
  const [pairingBusy, setPairingBusy] = useState<boolean>(false);
  const [pairingModalError, setPairingModalError] = useState<string | null>(null);
  const createJobPanelRef = useRef<HTMLElement | null>(null);
  const createJobErrorId = useId();
  const createJobValidation = useFormValidation<'device' | 'source' | 'nasTarget'>();
  const pairingFormRef = useRef<HTMLDivElement | null>(null);
  const pairingErrorId = useId();
  const pairingValidation = useFormValidation<'nasUrl'>();
  const pairingTextareaRef = useRef<HTMLTextAreaElement>(null);
  const [nowSec, setNowSec] = useState<number>(() => performance.now() / 1000);

  const [revokeTargetDevice, setRevokeTargetDevice] = useState<PcBackupDeviceItem | null>(null);
  const [revokeModalError, setRevokeModalError] = useState<string | null>(null);
  const [expandedIssuesJobs, setExpandedIssuesJobs] = useState<Record<string, boolean>>({});

  const [liveLoaded, setLiveLoaded] = useState<boolean>(false);
  const [loadingStatus, setLoadingStatus] = useState<boolean>(
    () => typeof window !== 'undefined' && resolveWorkbenchRuntimeContext('pcbackup') !== null,
  );
  const [loadingDirectories, setLoadingDirectories] = useState<boolean>(false);
  const [dirLoadError, setDirLoadError] = useState<string | null>(null);
  const dirBrowseSeqRef = useRef(0);
  const mountedRef = useRef<boolean>(true);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const statusSeqRef = useRef<number>(0);
  const statusControllerRef = useRef<AbortController | null>(null);
  const jobsControllerRef = useRef<AbortController | null>(null);
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      statusControllerRef.current?.abort();
      statusControllerRef.current = null;
      jobsControllerRef.current?.abort();
      jobsControllerRef.current = null;
    };
  }, []);
  const [actionError, setActionError] = useState<string | null>(null);
  const toast = useToast();
  const onWindows = typeof navigator !== 'undefined' && (
    /Windows NT/i.test(navigator.userAgent) || /^Win/i.test(navigator.platform)
  );
  const companionDownloadUrl = companionRelease.available ? companionRelease.downloadUrl : null;

  const selectableDevices = useMemo(() => getSelectableDevices(devices), [devices]);
  const deviceDisplayLabels = useMemo(
    () => buildPcBackupDeviceDisplayLabels(devices),
    [devices],
  );
  const deviceById = useMemo(
    () => new Map(devices.map((dev) => [dev.deviceId, dev])),
    [devices],
  );
  const selectedDeviceObj = useMemo(
    () => selectableDevices.find((d) => d.deviceId === selectedDeviceId) ?? null,
    [selectableDevices, selectedDeviceId],
  );
  const selectableSources = useMemo(
    () => getSelectableSourcesForDevice(selectedDeviceObj),
    [selectedDeviceObj],
  );
  const selectedSourceObj = useMemo(
    () => selectableSources.find((s) => s.sourceId === selectedSourceId) ?? null,
    [selectableSources, selectedSourceId],
  );
  const deviceOptions = useMemo<AdaptivePickerOption[]>(
    () =>
      selectableDevices.map((dev) => {
        const authorizedCount = getSelectableSourcesForDevice(dev).length;
        return {
          value: dev.deviceId,
          label: deviceDisplayLabels.get(dev.deviceId) ?? dev.deviceName,
          description: `${dev.online ? '在线' : '离线'} · 已授权 ${authorizedCount} 个目录`,
        };
      }),
    [selectableDevices, deviceDisplayLabels],
  );
  const sourceOptions = useMemo<AdaptivePickerOption[]>(
    () => selectableSources.map((src) => ({
      value: src.sourceId,
      label: src.displayName,
      description: src.displayPath,
    })),
    [selectableSources],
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
    setNowSec(performance.now() / 1000);
    const timer = window.setInterval(() => {
      setNowSec(performance.now() / 1000);
    }, 1000);
    return () => window.clearInterval(timer);
  }, [pairingModalOpen, pairingBundleResult]);

  const fetchLiveStatus = useCallback(
    async (opts?: { signal?: AbortSignal }) => {
      if (typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('pcbackup');
      if (!ctx) {
        return false;
      }
      statusControllerRef.current?.abort();
      jobsControllerRef.current?.abort();
      jobsControllerRef.current = null;
      const controller = new AbortController();
      statusControllerRef.current = controller;
      const onExternalAbort = () => {
        controller.abort();
      };
      if (opts?.signal) {
        if (opts.signal.aborted) {
          controller.abort();
        } else {
          opts.signal.addEventListener('abort', onExternalAbort, { once: true });
        }
      }
      const reqSeq = ++statusSeqRef.current;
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
        }>(ctx, '/api/status', { signal: controller.signal });
        if (controller.signal.aborted || reqSeq !== statusSeqRef.current || !mountedRef.current) {
          return false;
        }
        if (!res.ok || !res.data || res.data.ok !== true) {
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
        return true;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (statusControllerRef.current === controller) {
          statusControllerRef.current = null;
        }
        if (reqSeq === statusSeqRef.current && mountedRef.current) {
          setLoadingStatus(false);
        }
      }
    },
    [],
  );

  const fetchLiveJobsLight = useCallback(
    async (opts?: {
      signal?: AbortSignal;
      silent?: boolean;
      advanceSeq?: boolean;
    }): Promise<PcBackupJobItem[] | null> => {
      if (typeof window === 'undefined') {
        return null;
      }
      const ctx = resolveWorkbenchRuntimeContext('pcbackup');
      if (!ctx) {
        return null;
      }
      if (opts?.advanceSeq) {
        statusSeqRef.current += 1;
        statusControllerRef.current?.abort();
        statusControllerRef.current = null;
        if (mountedRef.current) {
          setLoadingStatus(false);
        }
      }
      jobsControllerRef.current?.abort();
      const controller = new AbortController();
      jobsControllerRef.current = controller;
      const onExternalAbort = () => {
        controller.abort();
      };
      if (opts?.signal) {
        if (opts.signal.aborted) {
          controller.abort();
        } else {
          opts.signal.addEventListener('abort', onExternalAbort, { once: true });
        }
      }
      const reqSeq = statusSeqRef.current;
      try {
        const res = await workbenchApiGet<{
          ok?: boolean;
          jobs?: PcBackupJobItem[];
          devices?: PcBackupDeviceItem[];
        }>(ctx, '/api/jobs?mode=light', { signal: controller.signal });
        if (controller.signal.aborted || reqSeq !== statusSeqRef.current || !mountedRef.current) {
          return null;
        }
        if (!res.ok || !res.data || res.data.ok !== true) {
          if (!opts?.silent) {
            setActionError(res.error || '读取 PC 备份任务状态失败');
          }
          return null;
        }
        const nextJobs = Array.isArray(res.data.jobs) ? res.data.jobs : [];
        setJobs(nextJobs);
        if (Array.isArray(res.data.devices)) {
          setDevices(res.data.devices);
        }
        if (!opts?.silent) {
          setActionError(null);
        }
        return nextJobs;
      } catch {
        return null;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (jobsControllerRef.current === controller) {
          jobsControllerRef.current = null;
        }
      }
    },
    [],
  );

  useEffect(() => {
    if (typeof window === 'undefined') {
      return;
    }
    const controller = new AbortController();
    void fetchLiveStatus({ signal: controller.signal });
    return () => {
      controller.abort();
    };
  }, [fetchLiveStatus]);

  const hasActiveJobs = hasActivePcBackupJobs(jobs);
  const pollPcBackupJobs = useCallback(
    async (signal: AbortSignal) => {
      const nextJobs = await fetchLiveJobsLight({ signal, silent: true });
      if (nextJobs !== null) {
        return hasActivePcBackupJobs(nextJobs);
      }
      return true;
    },
    [fetchLiveJobsLight],
  );

  useVisibilityPolling({
    enabled: hasActiveJobs && !loadingStatus && !mutationBusy,
    intervalMs: PCBACKUP_JOB_POLL_INTERVAL_MS,
    poll: pollPcBackupJobs,
  });

  const handleOpenPairingModal = () => {
    setActionError(null);
    setPairingModalError(null);
    setPairingBundleResult(null);
    setPairingNasUrl(
      buildDefaultLanHttpsNasUrl(
        typeof window !== 'undefined' ? window.location.href : null,
        lanTlsPort,
      ),
    );
    setPairingModalOpen(true);
  };

  const handleClosePairingModal = () => {
    if (pairingBusy) {
      return;
    }
    setPairingModalError(null);
    pairingValidation.reset();
    setPairingModalOpen(false);
  };

  const handleGeneratePairing = async () => {
    if (pairingBusy) {
      return;
    }
    pairingValidation.setFieldErrors({}, null, false);
    const urlCheck = validateHttpsUrl(pairingNasUrl);
    if (!urlCheck.valid) {
      setPairingModalError(urlCheck.message);
      pairingValidation.setFieldErrors({ nasUrl: urlCheck.message }, urlCheck.message, true);
      scheduleFocusFirstInvalidField(() => pairingFormRef.current);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      setPairingModalError('当前未连接到 PC 备份服务端接口');
      return;
    }
    setPairingBusy(true);
    setPairingModalError(null);
    const requestedAt = performance.now() / 1000;
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        pairingId?: string;
        nasUrl?: string;
        certSha256?: string;
        ttlSec?: number;
        pairingBundle?: string;
      }>(ctx, '/api/companion/pairings', {
        nasUrl: pairingNasUrl.trim(),
        label: pairingLabel.trim(),
      });
      if (!res.ok || !res.data?.pairingBundle) {
        setPairingModalError(res.error || '生成一次性配对串失败');
        return;
      }
      setNowSec(performance.now() / 1000);
      setPairingBundleResult({
        pairingId: res.data.pairingId || 'pair',
        nasUrl: res.data.nasUrl || pairingNasUrl.trim(),
        certSha256: res.data.certSha256 || lanTlsCertSha256,
        deadlineSec: requestedAt + (res.data.ttlSec ?? 600),
        pairingBundle: res.data.pairingBundle,
      });
    } finally {
      setPairingBusy(false);
    }
  };

  const handleCopyPairingBundle = async () => {
    if (!pairingBundleResult?.pairingBundle || performance.now() / 1000 >= pairingBundleResult.deadlineSec) {
      return;
    }
    const copied = await copyTextToClipboard(pairingBundleResult.pairingBundle, {
      focusAnchor: pairingTextareaRef.current,
    });
    if (copied) {
      toast('已复制配对串，请在 Windows 伴侣中粘贴并连接。');
      return;
    }
    pairingTextareaRef.current?.focus();
    pairingTextareaRef.current?.select();
    toast('请手动全选下方配对串文本框并复制（当前宿主环境未开放自动剪贴板写入）。');
  };

  const handleConfirmRevokeDevice = async () => {
    if (!revokeTargetDevice || mutationBusy) {
      return;
    }
    const target = revokeTargetDevice;
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      setRevokeModalError('当前未连接到 PC 备份服务端接口');
      return;
    }
    setMutationBusy(true);
    setRevokeModalError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/companion/devices/revoke', {
        deviceId: target.deviceId,
      });
      if (!res.ok) {
        setRevokeModalError(res.error || '吊销设备授权失败');
        return;
      }
      setRevokeModalError(null);
      setRevokeTargetDevice(null);
      const targetLabel = deviceDisplayLabels.get(target.deviceId) ?? target.deviceName;
      await fetchLiveStatus();
      toast(`已吊销电脑「${targetLabel}」的同步令牌（NAS 已提交的历史备份文件完整保留）`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleCreateJob = async () => {
    createJobValidation.setFieldErrors({}, null, false);
    const dev = selectedDeviceObj;
    const src = selectableSources.find((s) => s.sourceId === selectedSourceId);
    if (!dev) {
      const msg = '请先选择已配对的 Windows 电脑（若暂无设备请先完成配对）。';
      createJobValidation.setFieldErrors({ device: msg }, null, true);
      scheduleFocusFirstInvalidField(() => createJobPanelRef.current);
      return;
    }
    if (!src) {
      const msg = '请先选择该电脑在本机已授权的目录。';
      createJobValidation.setFieldErrors({ source: msg }, null, true);
      scheduleFocusFirstInvalidField(() => createJobPanelRef.current);
      return;
    }
    if (!nasTargetPath.trim()) {
      const msg = '请先选择小米 NAS 目标备份目录。';
      createJobValidation.setFieldErrors({ nasTarget: msg }, null, true);
      scheduleFocusFirstInvalidField(() => createJobPanelRef.current);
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
      const clampedMaxVersions = Math.max(1, Math.min(1000, Math.round(retentionMaxVersions || 10)));
      const clampedDays = Math.max(1, Math.min(3650, Math.round(retentionDays || 30)));
      const retentionPolicy: PcBackupRetentionPolicy = {
        mode: retentionMode,
        maxVersions: clampedMaxVersions,
        retentionDays: clampedDays,
      };
      const res = await workbenchApiPost<{ ok?: boolean; job?: PcBackupJobItem }>(ctx, '/api/jobs', {
        deviceId: dev.deviceId,
        sourceId: src.sourceId,
        nasTargetPath,
        schedule,
        retentionPolicy,
      });
      if (!res.ok || !res.data?.job) {
        setActionError(res.error || '创建 PC 增量备份任务失败');
        return;
      }
      await fetchLiveStatus();
      const createdDeviceLabel =
        res.data.job.deviceId === dev.deviceId &&
        dev.deviceName.trim() === res.data.job.pcName.trim()
          ? (deviceDisplayLabels.get(dev.deviceId) ?? res.data.job.pcName)
          : res.data.job.pcName;
      toast(
        `已创建 PC 备份任务：${createdDeviceLabel} · ${res.data.job.sourcePath} → NAS (${res.data.job.nasTargetPath})`,
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleJobAction = async (
    jobId: string,
    action: 'trigger' | 'full_verify' | 'pause' | 'resume' | 'delete',
  ): Promise<string | null> => {
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      return '缺少 PC 备份后端会话上下文，无法执行任务操作。';
    }
    const originEl = action === 'delete' ? getActiveElementInRoot(containerRef.current) : null;
    const candidateIds =
      action === 'delete'
        ? [
            ...resolveNeighborItemIds(jobs, jobId).map((id) => `pcbackup-delete-${id}`),
            'pcbackup-create-job-btn',
            'pcbackup-choose-nas-btn',
          ]
        : [];
    setMutationBusy(true);
    setActionError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/jobs/action', {
        jobId,
        action,
      });
      if (!res.ok) {
        const errMsg = res.error || '操作 PC 备份任务失败';
        setActionError(errMsg);
        return errMsg;
      }
      await fetchLiveJobsLight({ advanceSeq: true });
      const msgMap: Record<typeof action, string> = {
        trigger: '已向 Windows 伴侣下发立即增量备份指令（具体执行进度由伴侣回传）',
        full_verify: '已下发完整哈希校验扫描指令（将忽略本地缓存重新核验文件摘要）',
        pause: '已在 NAS 端暂停任务并保留分片断点',
        resume: '已恢复 PC 备份任务调度',
        delete: '已删除 PC 备份任务（NAS 数据目录下的已落盘备份文件完整保留）',
      };
      toast(msgMap[action]);
      if (action === 'delete' && mountedRef.current) {
        scheduleFocusAfterRemoval(containerRef.current, candidateIds, originEl);
      }
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  const handleOpenRetentionModal = (job: PcBackupJobItem) => {
    const policy = job.retentionPolicy ?? { mode: 'off', maxVersions: 10, retentionDays: 30 };
    setEditRetentionMode(policy.mode);
    setEditRetentionMaxVersions(policy.maxVersions || 10);
    setEditRetentionDays(policy.retentionDays || 30);
    setRetentionModalError(null);
    setRetentionEditJob(job);
  };

  const handleSaveRetentionPolicy = async () => {
    if (!retentionEditJob || retentionModalBusy) {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      setRetentionModalError('当前未连接到 PC 备份服务端接口');
      return;
    }
    setRetentionModalBusy(true);
    setRetentionModalError(null);
    try {
      const policy: PcBackupRetentionPolicy = {
        mode: editRetentionMode,
        maxVersions: Math.max(1, Math.min(1000, Math.round(editRetentionMaxVersions || 10))),
        retentionDays: Math.max(1, Math.min(3650, Math.round(editRetentionDays || 30))),
      };
      const res = await workbenchApiPost<{
        ok?: boolean;
        job?: PcBackupJobItem;
        prunedCount?: number;
      }>(ctx, '/api/jobs/retention', {
        jobId: retentionEditJob.id,
        retentionPolicy: policy,
      });
      if (!res.ok || !res.data?.job) {
        setRetentionModalError(res.error || '更新版本保留策略失败');
        return;
      }
      const updated = res.data.job;
      setJobs((prev) => prev.map((j) => (j.id === updated.id ? updated : j)));
      const pruned = res.data.prunedCount ?? 0;
      setRetentionEditJob(null);
      toast(
        pruned > 0
          ? `已更新版本策略：${formatPcBackupRetentionLabel(policy)}，并清理了 ${pruned} 个过期历史版本`
          : `已更新版本策略：${formatPcBackupRetentionLabel(policy)}`,
      );
    } finally {
      setRetentionModalBusy(false);
    }
  };

  const fetchBrowseDirectory = useCallback(
    async (jobId: string, path: string, showDeleted: boolean) => {
      const ctx = resolveWorkbenchRuntimeContext('pcbackup');
      if (!ctx) {
        setBrowseError('当前未连接到 PC 备份服务端接口');
        return;
      }
      setBrowseLoading(true);
      setBrowseError(null);
      try {
        const params = new URLSearchParams({
          jobId,
          path,
          includeDeleted: showDeleted ? '1' : '0',
        });
        const res = await workbenchApiGet<{
          ok?: boolean;
          entries?: PcBackupBrowseEntry[];
        }>(ctx, `/api/jobs/browse?${params.toString()}`);
        if (!res.ok || !res.data || res.data.ok !== true) {
          setBrowseError(res.error || '读取备份文件列表失败');
          setBrowseEntries([]);
          return;
        }
        setBrowseEntries(Array.isArray(res.data.entries) ? res.data.entries : []);
      } finally {
        setBrowseLoading(false);
      }
    },
    [],
  );

  const fetchFileVersions = useCallback(async (jobId: string, relPath: string) => {
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      setRestoreActionError('当前未连接到 PC 备份服务端接口');
      return;
    }
    setSelectedFileRelPath(relPath);
    setVersionsLoading(true);
    setRestoreActionError(null);
    try {
      const params = new URLSearchParams({ jobId, relPath });
      const res = await workbenchApiGet<PcBackupFileVersionsResponse>(
        ctx,
        `/api/jobs/versions?${params.toString()}`,
      );
      if (!res.ok || !res.data || res.data.ok !== true) {
        setRestoreActionError(res.error || '获取文件历史版本失败');
        setVersionsData(null);
        return;
      }
      setVersionsData(res.data);
    } finally {
      setVersionsLoading(false);
    }
  }, []);

  const handleOpenRestoreBrowser = (job: PcBackupJobItem) => {
    setRestoreJob(job);
    setBrowsePath('');
    setIncludeDeleted(false);
    setBrowseEntries([]);
    setBrowseError(null);
    setSelectedFileRelPath(null);
    setVersionsData(null);
    setRestoreActionError(null);
    setCustomRestoreRequest(null);
    void fetchBrowseDirectory(job.id, '', false);
  };

  const handleDownloadFile = async (
    jobId: string,
    relPath: string,
    versionId?: string | null,
  ) => {
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      setRestoreActionError('当前未连接到 PC 备份服务端接口');
      return;
    }
    setRestoreBusy(true);
    setRestoreActionError(null);
    try {
      const params = new URLSearchParams({ jobId, relPath });
      if (versionId && versionId !== 'current') {
        params.set('versionId', versionId);
      }
      const url = buildEndpointUrl(ctx.basePath, `/api/jobs/download?${params.toString()}`, ctx.assetBase);
      const headers: Record<string, string> = {};
      if (ctx.sessionToken) {
        headers[ctx.sessionHeaderName] = ctx.sessionToken;
      }
      const resp = await fetch(url, {
        method: 'GET',
        credentials: 'same-origin',
        headers,
      });
      if (!resp.ok) {
        let errText = `下载失败 (HTTP ${resp.status})`;
        try {
          const errJson = (await resp.json()) as { error?: string };
          if (errJson?.error) errText = errJson.error;
        } catch {
          // ignore non-json error
        }
        setRestoreActionError(errText);
        return;
      }
      const blob = await resp.blob();
      const baseName = relPath.split('/').pop() || 'backup-file';
      const dlName =
        versionId && versionId !== 'current'
          ? `${baseName.replace(/(\.[^.]+)?$/, `.${versionId}$1`)}`
          : baseName;
      const objUrl = URL.createObjectURL(blob);
      try {
        const anchor = document.createElement('a');
        anchor.href = objUrl;
        anchor.download = dlName;
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
      } finally {
        window.setTimeout(() => URL.revokeObjectURL(objUrl), 1500);
      }
      toast(`已开始下载：${dlName}`);
    } catch {
      setRestoreActionError('下载文件时发生网络错误，请重试');
    } finally {
      setRestoreBusy(false);
    }
  };

  const handleRestoreVersion = async (
    jobId: string,
    relPath: string,
    versionId: string | null,
    targetMode: 'original' | 'custom',
    targetDir?: string,
  ) => {
    const ctx = resolveWorkbenchRuntimeContext('pcbackup');
    if (!ctx) {
      setRestoreActionError('当前未连接到 PC 备份服务端接口');
      return;
    }
    setRestoreBusy(true);
    setRestoreActionError(null);
    try {
      const res = await workbenchApiPost<{
        ok?: boolean;
        restoredPath?: string;
        job?: PcBackupJobItem;
      }>(ctx, '/api/jobs/restore', {
        jobId,
        relPath,
        versionId: versionId || 'current',
        targetMode,
        ...(targetMode === 'custom' && targetDir ? { targetDir } : {}),
      });
      if (!res.ok || !res.data?.ok) {
        setRestoreActionError(res.error || '恢复文件失败');
        return;
      }
      if (res.data.job) {
        const updatedJob = res.data.job;
        setJobs((prev) => prev.map((j) => (j.id === updatedJob.id ? updatedJob : j)));
        if (restoreJob && restoreJob.id === updatedJob.id) {
          setRestoreJob(updatedJob);
        }
      }
      toast(`已恢复文件至：${res.data.restoredPath || relPath}`);
      if (targetMode === 'original') {
        void fetchBrowseDirectory(jobId, browsePath, includeDeleted);
        void fetchFileVersions(jobId, relPath);
      }
    } finally {
      setRestoreBusy(false);
    }
  };

  const handleBrowseDirectories = async (parentPath?: string) => {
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
    <div ref={containerRef} className="hg-workbench-stack" data-testid="pcbackup-workbench">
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
              <h2 className="hg-dm-panel-title">已配对 Windows 伴侣设备</h2>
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
                      <span className="hg-dm-drive-dev">
                        {deviceDisplayLabels.get(dev.deviceId) ?? dev.deviceName}
                      </span>
                      <span className="hg-dm-drive-meta">
                        v{dev.clientVersion}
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
                          onClick={() => {
                            setRevokeModalError(null);
                            setRevokeTargetDevice(dev);
                          }}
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
                            {src.displayPath}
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
      <section ref={createJobPanelRef} className="hg-dm-panel" data-testid="pcbackup-wizard-panel">
        <div className="hg-dm-panel-head" style={{ flexWrap: 'wrap', gap: 8 }}>
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="pc-sync" size={18} />
            </span>
            <div>
              <h2 className="hg-dm-panel-title">新建单向增量备份任务</h2>
            </div>
          </div>
          <span className="hg-dm-status-pill hg-pill-system">测试版</span>
        </div>

        <div className="hg-wb-grid-2">
          <div style={{ minWidth: 0 }}>
            <label className="hg-field-label" htmlFor="pcbackup-device-select">
              1 · 选择已配对 Windows 电脑
            </label>
            <AdaptivePicker
              id="pcbackup-device-select"
              sheetTitle="选择已配对 Windows 电脑"
              variant="dual-line"
              options={deviceOptions}
              value={selectedDeviceId}
              disabled={deviceOptions.length === 0}
              triggerLabel={deviceOptions.length === 0 ? '暂无可用已配对设备（请先完成配对）' : undefined}
              {...createJobValidation.getFieldAriaProps('device', { errorId: createJobErrorId })}
              onChange={(nextId) => {
                setSelectedDeviceId(nextId);
                createJobValidation.clearFieldError('device');
              }}
              testId="pcbackup-device-select"
            />
          </div>

          <div style={{ minWidth: 0 }}>
            <label className="hg-field-label" htmlFor="pcbackup-source-select">
              2 · 选择该电脑在本机已授权的目录
            </label>
            <AdaptivePicker
              id="pcbackup-source-select"
              sheetTitle="选择已授权目录"
              variant="dual-line"
              options={sourceOptions}
              value={selectedSourceId}
              disabled={sourceOptions.length === 0}
              triggerLabel={sourceOptions.length === 0 ? '该设备暂无本机已授权目录' : undefined}
              {...createJobValidation.getFieldAriaProps('source', { errorId: createJobErrorId })}
              onChange={(nextId) => {
                setSelectedSourceId(nextId);
                createJobValidation.clearFieldError('source');
              }}
              testId="pcbackup-source-select"
            />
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
              {...createJobValidation.getFieldAriaProps('nasTarget', { errorId: createJobErrorId })}
            />
            <button
              id="pcbackup-choose-nas-btn"
              type="button"
              className="hg-btn"
              onClick={() => {
                setFolderModalOpen(true);
                void handleBrowseDirectories();
              }}
              data-testid="pcbackup-choose-nas-btn"
            >
              <HyperGlassIcon name="folder" size={14} />
              <span>选择目录…</span>
            </button>
          </div>
        </div>

        <div className="hg-wb-grid-2">
          <div style={{ minWidth: 0 }}>
            <label className="hg-field-label" htmlFor="pcbackup-retention-mode-picker">
              4 · 历史版本保留策略（防误改与误删覆盖）
            </label>
            <AdaptivePicker
              id="pcbackup-retention-mode-picker"
              sheetTitle="选择历史版本保留策略"
              variant="dual-line"
              options={PCBACKUP_RETENTION_MODE_OPTIONS}
              value={retentionMode}
              onChange={setRetentionMode}
              testId="pcbackup-retention-mode-picker"
            />
          </div>
          {retentionMode === 'count' ? (
            <div style={{ minWidth: 0 }}>
              <label className="hg-field-label" htmlFor="pcbackup-retention-max-versions">
                保留最新历史版本数（1–1000）
              </label>
              <HyperGlassNumberInput
                id="pcbackup-retention-max-versions"
                stepperLabel="保留最新历史版本数"
                min={1}
                max={1000}
                step={1}
                inputClassName="hg-tabular-nums"
                value={retentionMaxVersions}
                onChange={(val) => setRetentionMaxVersions(Number(val) || 1)}
                data-testid="pcbackup-retention-max-versions"
              />
            </div>
          ) : retentionMode === 'days' ? (
            <div style={{ minWidth: 0 }}>
              <label className="hg-field-label" htmlFor="pcbackup-retention-days">
                历史版本保留天数（1–3650 天）
              </label>
              <HyperGlassNumberInput
                id="pcbackup-retention-days"
                stepperLabel="历史版本保留天数"
                min={1}
                max={3650}
                step={1}
                unit="天"
                inputClassName="hg-tabular-nums"
                value={retentionDays}
                onChange={(val) => setRetentionDays(Number(val) || 1)}
                data-testid="pcbackup-retention-days"
              />
            </div>
          ) : (
            <div style={{ minWidth: 0, display: 'flex', alignItems: 'flex-end' }}>
              <div className="hg-modal-info-box" style={{ width: '100%', padding: '8px 10px' }}>
                默认关闭，仅保留最新镜像文件，不额外归档修改前历史版本；需要时可切换为按版本数量或按天数保留。
              </div>
            </div>
          )}
        </div>

        {(() => {
          const pcBackupMissingHint = !selectedDeviceId
            ? '请先在步骤 1 选择已配对 Windows 电脑，即可创建任务'
            : !selectedSourceId
              ? '请先在步骤 2 选择该电脑在本机已授权的目录，即可创建任务'
              : !nasTargetPath.trim()
                ? '请先在步骤 3 选择小米 NAS 目标目录，即可创建任务'
                : null;
          const selectedDeviceLabel = selectedDeviceObj
            ? (deviceDisplayLabels.get(selectedDeviceObj.deviceId) ?? selectedDeviceObj.deviceName)
            : '';
          const pcBackupRouteSource =
            selectedDeviceObj && selectedSourceObj
              ? `${selectedDeviceLabel} · ${selectedSourceObj.displayPath}`
              : selectedDeviceObj
                ? `${selectedDeviceLabel} · 待选择`
                : '待选择';
          const pcBackupRouteDestination = nasTargetPath.trim()
            ? `小米 NAS · ${nasTargetPath.trim()}`
            : '小米 NAS · 待选择';
          const pcBackupInlineHint = !selectedDeviceId
            ? '请先选择已配对 Windows 电脑'
            : !selectedSourceId
              ? '请先选择已授权的本机目录'
              : !nasTargetPath.trim()
                ? '请先选择小米 NAS 目标目录'
                : null;
          return (
            <>
              <TransferRouteSummary
                directionLabel="Windows → 小米 NAS（单向增量）"
                source={pcBackupRouteSource}
                destination={pcBackupRouteDestination}
                sourcePending={!selectedDeviceObj || !selectedSourceObj}
                destinationPending={!nasTargetPath.trim()}
                statusHint={pcBackupMissingHint}
                testId="pcbackup-route-summary"
                directionTestId="pcbackup-summary-direction"
                sourceTestId="pcbackup-summary-source"
                destinationTestId="pcbackup-summary-destination"
                statusHintTestId="pcbackup-route-summary-hint"
              />

              <div className="hg-wb-toolbar">
                <div ref={schedulePicker.anchor}>
                  <AdaptivePicker
                    label="5 · 自动备份计划"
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
                <div className="hg-submit-inline-wrap">
                  {pcBackupInlineHint ? (
                    <span
                      id="pcbackup-create-job-hint"
                      className="hg-submit-inline-hint"
                      role="status"
                      data-testid="pcbackup-create-job-hint"
                    >
                      <HyperGlassIcon name="info-circle" size={14} />
                      <span>{pcBackupInlineHint}</span>
                    </span>
                  ) : null}
                  <button
                    id="pcbackup-create-job-btn"
                    type="button"
                    className="hg-btn hg-btn-primary"
                    disabled={mutationBusy}
                    aria-describedby={
                      createJobValidation.activeError
                        ? createJobErrorId
                        : pcBackupInlineHint
                          ? 'pcbackup-create-job-hint'
                          : undefined
                    }
                    onClick={() => void handleCreateJob()}
                    data-testid="pcbackup-create-job-btn"
                  >
                    <HyperGlassIcon name="check-circle" size={15} />
                    <span>创建增量备份任务</span>
                  </button>
                </div>
              </div>
              {createJobValidation.activeError ? (
                <p
                  id={createJobErrorId}
                  role="alert"
                  className="hg-field-hint is-error"
                  data-testid="pcbackup-create-job-error"
                >
                  {createJobValidation.activeError}
                </p>
              ) : null}
            </>
          );
        })()}
      </section>

      {/* Panel 3: Active Backup Jobs, Progress & Recovery Guidance */}
      <section className="hg-dm-panel" data-testid="pcbackup-jobs-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="storage-pool" size={18} />
            </span>
            <div>
              <h2 className="hg-dm-panel-title">增量备份任务与恢复指引</h2>
            </div>
          </div>
        </div>

        <div className="hg-modal-info-box" data-testid="pcbackup-recovery-note">
          {PC_BACKUP_NON_DESTRUCTIVE_RECOVERY_NOTE}
        </div>

        <div className="hg-dm-docker-list" data-testid="pcbackup-jobs-list">
          <WorkbenchListState
            isLoading={loadingStatus}
            isLoaded={liveLoaded}
            isEmpty={jobs.length === 0}
            loadingText="正在读取 PC 增量备份任务列表…"
            errorText="尚未获取到 PC 增量备份任务列表，请刷新重试。"
            emptyText={
              poolReady
                ? '已连接 PC 备份服务端 · 当前暂无备份任务，请先配对电脑并授权本机目录后在上方创建。'
                : '已连接 PC 备份服务端 · 数据存储池暂未就绪（/nas/pool0），挂载就绪后可创建备份任务。'
            }
            testId="pcbackup-live-empty-state"
          >
            {jobs.map((job) => {
            const presentation = resolvePcBackupJobPresentation(job);
            const { progress } = presentation;
            const summary = job.reportSummary;
            const issues = summary?.issues ?? [];
            const issuesExpanded = Boolean(expandedIssuesJobs[job.id]);
            const canPauseResume = !job.deviceRevoked;
            const matchedDevice = job.deviceId ? deviceById.get(job.deviceId) : undefined;
            const jobDeviceLabel =
              matchedDevice && matchedDevice.deviceName.trim() === job.pcName.trim()
                ? (deviceDisplayLabels.get(matchedDevice.deviceId) ?? job.pcName)
                : job.pcName;
            return (
              <div
                key={job.id}
                className="hg-dm-drive-card"
                data-testid={`pcbackup-job-${job.id}`}
              >
                <div className="hg-dm-drive-head" style={{ flexWrap: 'wrap' }}>
                  <div className="hg-dm-drive-title-group" style={{ flex: '1 1 220px', minWidth: 0 }}>
                    <span className="hg-dm-drive-dev">{jobDeviceLabel}</span>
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
                      className="hg-btn hg-btn-sm hg-btn-primary"
                      disabled={mutationBusy || !poolReady}
                      onClick={() => handleOpenRestoreBrowser(job)}
                      data-testid={`pcbackup-restore-${job.id}`}
                    >
                      <HyperGlassIcon name="rollback" size={14} />
                      <span>浏览与恢复</span>
                    </button>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      disabled={mutationBusy}
                      onClick={() => handleOpenRetentionModal(job)}
                      data-testid={`pcbackup-retention-${job.id}`}
                    >
                      <HyperGlassIcon name="settings-gear" size={14} />
                      <span>版本策略</span>
                    </button>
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
                      id={`pcbackup-delete-${job.id}`}
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                      disabled={mutationBusy}
                      onClick={() => {
                        confirmAction.requestConfirm({
                          modalId: 'pcbackup-confirm-delete-job-modal',
                          title: '删除 PC 备份任务',
                          subtitle: `${job.pcName} · ${job.sourceName || job.sourcePath}`,
                          warning:
                            '删除后将移除该 PC 增量备份任务配置并停止后续自动同步；已经写入小米 NAS 存储池的历史备份文件会完整保留，不会被删除。',
                          confirmLabel: '确认删除任务',
                          busyLabel: '正在删除任务…',
                          triggerElementId: `pcbackup-delete-${job.id}`,
                          onConfirm: () => handleJobAction(job.id, 'delete'),
                        });
                      }}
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
                  <span data-testid={`pcbackup-job-retention-${job.id}`}>
                    版本策略：{job.retentionLabel || formatPcBackupRetentionLabel(job.retentionPolicy)}
                  </span>
                  <span>·</span>
                  <span data-testid={`pcbackup-job-archive-usage-${job.id}`}>
                    历史归档：{job.versionArchiveBytesText || formatBytesHuman(job.versionArchiveBytes ?? 0)}（{job.versionArchiveCount ?? 0} 个版本）
                  </span>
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
                  <ProgressBar
                    trackOnly
                    ariaLabel={`${job.pcName} ${job.sourceName || job.sourcePath} 备份进度`}
                    model={{
                      kind: 'task',
                      fillPercent: progress.widthPercent,
                      tone:
                        progress.tone === 'success'
                          ? 'ok'
                          : progress.tone === 'warning'
                            ? 'warn'
                            : progress.tone === 'danger'
                              ? 'danger'
                              : 'primary',
                      valueLabel: progress.statusText,
                      statusLabel: null,
                      captionLabel: null,
                    }}
                  />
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
                      aria-expanded={issuesExpanded}
                      aria-controls={`pcbackup-issues-panel-${job.id}`}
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
                      <div id={`pcbackup-issues-panel-${job.id}`} className="hg-completed-path-list" style={{ marginTop: 8, overflowWrap: 'anywhere' }}>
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
          </WorkbenchListState>
        </div>
      </section>

      {/* Pairing Bundle Modal */}
      <HyperGlassModal
        isOpen={pairingModalOpen}
        modalId="pcbackup-pairing-modal"
        title="配对新的 Windows 电脑伴侣"
        subtitle="生成包含 TLS 证书指纹的 10 分钟一次性配对串"
        size="wide"
        closeDisabled={pairingBusy}
        triggerElementId="pcbackup-open-pairing-btn"
        backdropTestId="pcbackup-pairing-backdrop"
        dialogTestId="pcbackup-pairing-dialog"
        onClose={() => {
          pairingValidation.reset();
          handleClosePairingModal();
        }}
        footerError={pairingModalError}
        footerErrorId={pairingErrorId}
        footerErrorTestId="pcbackup-pairing-error"
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" disabled={pairingBusy} onClick={onRequestClose}>
              关闭
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={pairingBusy}
              onClick={() => void handleGeneratePairing()}
              data-testid="pcbackup-generate-pairing-btn"
            >
              <span>{pairingBusy ? '正在生成…' : '生成 10 分钟一次性配对串'}</span>
            </button>
          </>
        )}
      >
        <div ref={pairingFormRef} className="hg-workbench-stack">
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
              disabled={pairingBusy}
              {...pairingValidation.getFieldAriaProps('nasUrl', { errorId: pairingErrorId })}
              onChange={(e) => {
                setPairingNasUrl(e.target.value);
                setPairingModalError(null);
                pairingValidation.clearFieldError('nasUrl');
              }}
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
              disabled={pairingBusy}
              onChange={(e) => {
                setPairingLabel(e.target.value);
                setPairingModalError(null);
              }}
              placeholder="可选配对备注"
              data-testid="pcbackup-pairing-label"
            />
          </div>

          {pairingBundleResult ? (
            <div className="hg-route-summary-box" data-testid="pcbackup-pairing-result">
              <div className="hg-route-summary-row" style={{ flexWrap: 'wrap' }}>
                <strong>一次性配对串（单次兑换后立即失效）</strong>
                <span className="hg-dm-status-pill hg-pill-system hg-tabular-nums">
                  剩余有效期：{formatRemainingPairingSeconds(pairingBundleResult.deadlineSec, nowSec)}
                </span>
              </div>
              <label className="hg-field-label" htmlFor="pcbackup-pairing-bundle-text">
                复制下方完整字符串并粘贴至 Windows 伴侣客户端：
              </label>
              <HyperGlassTextarea
                ref={pairingTextareaRef}
                id="pcbackup-pairing-bundle-text"
                variant="code"
                readOnly
                rows={4}
                style={{ wordBreak: 'break-all' }}
                value={pairingBundleResult.pairingBundle}
                data-testid="pcbackup-pairing-bundle-text"
              />
              <div className="hg-wb-actions">
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-primary"
                  disabled={nowSec >= pairingBundleResult.deadlineSec}
                  onClick={() => void handleCopyPairingBundle()}
                  data-testid="pcbackup-copy-pairing-btn"
                >
                  <HyperGlassIcon name="copy" size={14} />
                  <span>复制配对串</span>
                </button>
                {onWindows && <OpenCompanionLink />}
              </div>
              <div
                className="hg-modal-info-box"
                role="status"
                data-testid="pcbackup-pairing-copy-notice"
              >
                {nowSec >= pairingBundleResult.deadlineSec ? '配对串已过期，请重新生成。' : '配对串包含 NAS 局域网 HTTPS 证书指纹，请复制到 Windows 伴侣客户端。'}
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
        subtitle={
          revokeTargetDevice
            ? (deviceDisplayLabels.get(revokeTargetDevice.deviceId) ?? revokeTargetDevice.deviceName)
            : undefined
        }
        closeDisabled={mutationBusy}
        dialogTestId="pcbackup-revoke-device-dialog"
        onClose={() => {
          if (!mutationBusy) {
            setRevokeModalError(null);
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
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          <div className="hg-modal-danger-box">
            吊销后，该 Windows 电脑持有的设备令牌与进行中的未提交会话将立即失效，后续同步请求将被 NAS 拒绝；
            <strong>已经提交写入到 NAS 存储池的历史备份文件将完整保留，不会被删除。</strong>
          </div>
          {revokeModalError ? (
            <div
              className="hg-modal-danger-box"
              role="alert"
              data-testid="pcbackup-revoke-error"
            >
              {revokeModalError}
            </div>
          ) : null}
        </div>
      </HyperGlassModal>

      {/* Retention Policy Settings Modal */}
      <HyperGlassModal
        isOpen={Boolean(retentionEditJob)}
        modalId="pcbackup-retention-modal"
        title="配置历史版本保留策略"
        subtitle={
          retentionEditJob
            ? `${retentionEditJob.pcName} · ${retentionEditJob.nasTargetPath}`
            : undefined
        }
        closeDisabled={retentionModalBusy}
        dialogTestId="pcbackup-retention-dialog"
        onClose={() => {
          if (!retentionModalBusy) {
            setRetentionModalError(null);
            setRetentionEditJob(null);
          }
        }}
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" disabled={retentionModalBusy} onClick={onRequestClose}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={retentionModalBusy}
              onClick={() => void handleSaveRetentionPolicy()}
              data-testid="pcbackup-save-retention-btn"
            >
              {retentionModalBusy ? '正在保存…' : '保存保留策略'}
            </button>
          </>
        )}
      >
        <div className="hg-workbench-stack" style={{ gap: 12 }}>
          <div>
            <label className="hg-field-label" htmlFor="pcbackup-edit-retention-mode">
              保留模式
            </label>
            <AdaptivePicker
              id="pcbackup-edit-retention-mode"
              sheetTitle="选择历史版本保留模式"
              variant="dual-line"
              options={PCBACKUP_RETENTION_MODE_OPTIONS}
              value={editRetentionMode}
              onChange={setEditRetentionMode}
              testId="pcbackup-edit-retention-mode"
            />
          </div>
          {editRetentionMode === 'count' ? (
            <div>
              <label className="hg-field-label" htmlFor="pcbackup-edit-retention-count">
                每个文件最多保留历史版本数（1–1000）
              </label>
              <HyperGlassNumberInput
                id="pcbackup-edit-retention-count"
                stepperLabel="每个文件最多保留历史版本数"
                min={1}
                max={1000}
                step={1}
                inputClassName="hg-tabular-nums"
                value={editRetentionMaxVersions}
                disabled={retentionModalBusy}
                onChange={(val) => setEditRetentionMaxVersions(Number(val) || 1)}
                data-testid="pcbackup-edit-retention-count"
              />
            </div>
          ) : editRetentionMode === 'days' ? (
            <div>
              <label className="hg-field-label" htmlFor="pcbackup-edit-retention-days">
                历史版本保留天数（1–3650 天）
              </label>
              <HyperGlassNumberInput
                id="pcbackup-edit-retention-days"
                stepperLabel="历史版本保留天数"
                min={1}
                max={3650}
                step={1}
                unit="天"
                inputClassName="hg-tabular-nums"
                value={editRetentionDays}
                disabled={retentionModalBusy}
                onChange={(val) => setEditRetentionDays(Number(val) || 1)}
                data-testid="pcbackup-edit-retention-days"
              />
            </div>
          ) : (
            <div className="hg-modal-info-box">
              关闭历史版本后，后续备份提交将不再归档旧版本，已归档的历史版本仍保留在归档目录中可供恢复。
            </div>
          )}
          <div className="hg-modal-info-box">
            保存后，若选择按版本数或按天数保留，系统会立即按新规则清理已过期的历史版本，且不会触碰当前最新备份镜像。
          </div>
          {retentionModalError ? (
            <div className="hg-modal-danger-box" role="alert" data-testid="pcbackup-retention-error">
              {retentionModalError}
            </div>
          ) : null}
        </div>
      </HyperGlassModal>

      {/* Web Restore File Browser Modal */}
      <HyperGlassModal
        isOpen={Boolean(restoreJob)}
        modalId="pcbackup-restore-modal"
        title="浏览与恢复备份文件"
        subtitle={
          restoreJob
            ? `${restoreJob.pcName} · ${restoreJob.nasTargetPath} · 历史归档 ${restoreJob.versionArchiveBytesText || formatBytesHuman(restoreJob.versionArchiveBytes ?? 0)}`
            : undefined
        }
        size="wide"
        closeDisabled={restoreBusy}
        dialogTestId="pcbackup-restore-dialog"
        onClose={() => {
          if (!restoreBusy) {
            setRestoreJob(null);
            setSelectedFileRelPath(null);
            setVersionsData(null);
            setRestoreActionError(null);
          }
        }}
        footer={({ onRequestClose }) => (
          <button type="button" className="hg-btn" disabled={restoreBusy} onClick={onRequestClose}>
            关闭
          </button>
        )}
      >
        {restoreJob ? (
          <div className="hg-workbench-stack" style={{ gap: 12 }}>
            {/* Breadcrumb & Toolbar */}
            <div
              className="hg-wb-actions"
              style={{ justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}
            >
              <div className="hg-wb-actions" style={{ flexWrap: 'wrap', gap: 4 }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={browseLoading || browsePath === ''}
                  onClick={() => {
                    setBrowsePath('');
                    setSelectedFileRelPath(null);
                    setVersionsData(null);
                    void fetchBrowseDirectory(restoreJob.id, '', includeDeleted);
                  }}
                  data-testid="pcbackup-restore-root-btn"
                >
                  <HyperGlassIcon name="folder" size={14} />
                  <span>根目录</span>
                </button>
                {browsePath
                  ? browsePath.split('/').map((seg, idx, arr) => {
                      const target = arr.slice(0, idx + 1).join('/');
                      const isLast = idx === arr.length - 1;
                      return (
                        <React.Fragment key={target}>
                          <span style={{ color: 'var(--text-muted)' }}>/</span>
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            disabled={browseLoading || isLast}
                            onClick={() => {
                              setBrowsePath(target);
                              setSelectedFileRelPath(null);
                              setVersionsData(null);
                              void fetchBrowseDirectory(restoreJob.id, target, includeDeleted);
                            }}
                          >
                            {seg}
                          </button>
                        </React.Fragment>
                      );
                    })
                  : null}
              </div>

              <div className="hg-wb-actions" style={{ flexWrap: 'wrap', gap: 8 }}>
                <HyperGlassCheckbox
                  id="pcbackup-restore-include-deleted"
                  checked={includeDeleted}
                  disabled={browseLoading}
                  onChange={(next) => {
                    setIncludeDeleted(next);
                    void fetchBrowseDirectory(restoreJob.id, browsePath, next);
                  }}
                  label="显示已删除项目"
                  testId="pcbackup-restore-include-deleted"
                />
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={browseLoading}
                  onClick={() => void fetchBrowseDirectory(restoreJob.id, browsePath, includeDeleted)}
                  data-testid="pcbackup-restore-refresh-btn"
                >
                  <HyperGlassIcon name="refresh" size={14} className={browseLoading ? 'hg-spin' : ''} />
                  <span>刷新</span>
                </button>
              </div>
            </div>

            {browseError ? (
              <div className="hg-modal-danger-box" role="alert" data-testid="pcbackup-browse-error">
                {browseError}
              </div>
            ) : null}

            {restoreActionError ? (
              <div className="hg-modal-danger-box" role="alert" data-testid="pcbackup-restore-error">
                {restoreActionError}
              </div>
            ) : null}

            {/* Directory & File Entries */}
            <div
              className="hg-dm-docker-list"
              style={{ maxHeight: 280, overflowY: 'auto' }}
              data-testid="pcbackup-restore-entries"
            >
              {browseLoading ? (
                <div className="hg-modal-info-box">正在加载目录内容…</div>
              ) : browseEntries.length === 0 ? (
                <div className="hg-dm-empty-box" data-testid="pcbackup-restore-empty">
                  当前目录下暂无可浏览的备份文件{includeDeleted ? '' : '（可勾选上方「显示已删除项目」查找已删除文件）'}。
                </div>
              ) : (
                browseEntries.map((entry) => {
                  const isSelected = selectedFileRelPath === entry.relPath;
                  return (
                    <div
                      key={`${entry.kind}:${entry.relPath}`}
                      className="hg-route-summary-box"
                      style={{
                        padding: '8px 10px',
                        borderColor: isSelected ? 'var(--accent-primary, #3b82f6)' : undefined,
                      }}
                      data-testid={`pcbackup-browse-entry-${entry.name}`}
                    >
                      <div
                        className="hg-route-summary-row"
                        style={{ flexWrap: 'wrap', gap: 8, alignItems: 'center' }}
                      >
                        <div
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 8,
                            minWidth: 0,
                            flex: '1 1 200px',
                          }}
                        >
                          <HyperGlassIcon
                            name={entry.kind === 'dir' ? 'folder' : 'plugin-files'}
                            size={16}
                          />
                          {entry.kind === 'dir' ? (
                            <button
                              type="button"
                              className="hg-btn hg-btn-sm"
                              style={{ padding: '2px 8px' }}
                              onClick={() => {
                                setBrowsePath(entry.relPath);
                                setSelectedFileRelPath(null);
                                setVersionsData(null);
                                void fetchBrowseDirectory(restoreJob.id, entry.relPath, includeDeleted);
                              }}
                            >
                              {entry.name}/
                            </button>
                          ) : (
                            <strong style={{ overflowWrap: 'anywhere' }}>{entry.name}</strong>
                          )}
                          {entry.deleted ? (
                            <span className="hg-dm-status-pill hg-pill-warn">已删除</span>
                          ) : null}
                          {entry.kind === 'file' && entry.versionCount > 0 ? (
                            <span className="hg-dm-status-pill hg-pill-system">
                              {entry.versionCount} 个历史版本
                            </span>
                          ) : null}
                        </div>

                        <div className="hg-wb-actions" style={{ gap: 6 }}>
                          {entry.kind === 'file' ? (
                            <>
                              <span
                                className="hg-tabular-nums"
                                style={{ fontSize: 12, color: 'var(--text-muted)' }}
                              >
                                {formatBytesHuman(entry.size)}
                              </span>
                              {!entry.deleted ? (
                                <button
                                  type="button"
                                  className="hg-btn hg-btn-sm"
                                  disabled={restoreBusy}
                                  onClick={() => void handleDownloadFile(restoreJob.id, entry.relPath, null)}
                                  data-testid={`pcbackup-download-current-${entry.name}`}
                                >
                                  <HyperGlassIcon name="download-install" size={14} />
                                  <span>下载</span>
                                </button>
                              ) : null}
                              <button
                                type="button"
                                className="hg-btn hg-btn-sm hg-btn-primary"
                                disabled={restoreBusy}
                                onClick={() => void fetchFileVersions(restoreJob.id, entry.relPath)}
                                data-testid={`pcbackup-inspect-versions-${entry.name}`}
                              >
                                <HyperGlassIcon name="rollback" size={14} />
                                <span>版本与恢复</span>
                              </button>
                            </>
                          ) : null}
                        </div>
                      </div>
                    </div>
                  );
                })
              )}
            </div>

            {/* Selected File Version History Inspector */}
            {selectedFileRelPath ? (
              <div
                className="hg-dm-drive-card"
                style={{ gap: 10 }}
                data-testid="pcbackup-version-history-panel"
              >
                <div className="hg-dm-drive-head" style={{ flexWrap: 'wrap' }}>
                  <div style={{ minWidth: 0 }}>
                    <strong>文件版本历史</strong>
                    <div className="hg-dm-drive-meta" style={{ overflowWrap: 'anywhere' }}>
                      {selectedFileRelPath}
                    </div>
                  </div>
                </div>

                {versionsLoading ? (
                  <div className="hg-modal-info-box">正在加载历史版本…</div>
                ) : versionsData ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                    {versionsData.current.exists ? (
                      <div className="hg-route-summary-box" style={{ padding: '8px 10px' }}>
                        <div className="hg-route-summary-row" style={{ flexWrap: 'wrap', gap: 8 }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                            <span className="hg-dm-status-pill hg-pill-ok">当前最新镜像</span>
                            <span className="hg-tabular-nums" style={{ fontSize: 12.5 }}>
                              {formatBytesHuman(versionsData.current.size)} · {formatUnixTime(versionsData.current.mtime)}
                            </span>
                          </div>
                          <div className="hg-wb-actions" style={{ gap: 6 }}>
                            <button
                              type="button"
                              className="hg-btn hg-btn-sm"
                              disabled={restoreBusy}
                              onClick={() =>
                                void handleDownloadFile(restoreJob.id, versionsData.relPath, 'current')
                              }
                            >
                              下载
                            </button>
                            <button
                              type="button"
                              className="hg-btn hg-btn-sm"
                              disabled={restoreBusy}
                              onClick={() => {
                                setCustomRestoreRequest({
                                  relPath: versionsData.relPath,
                                  versionId: 'current',
                                });
                                void handleBrowseDirectories();
                              }}
                            >
                              恢复到指定目录…
                            </button>
                          </div>
                        </div>
                      </div>
                    ) : (
                      <div className="hg-modal-info-box">
                        该文件当前在备份镜像中已删除，可从下方历史归档版本下载或一键恢复。
                      </div>
                    )}

                    {versionsData.versions.length === 0 ? (
                      <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                        暂无已归档的历史版本。开启「按版本数」或「按天数」保留策略后，后续文件修改或删除前会自动归档旧版本。
                      </div>
                    ) : (
                      versionsData.versions.map((ver) => (
                        <div
                          key={ver.versionId}
                          className="hg-route-summary-box"
                          style={{ padding: '8px 10px' }}
                          data-testid={`pcbackup-version-row-${ver.versionId}`}
                        >
                          <div className="hg-route-summary-row" style={{ flexWrap: 'wrap', gap: 8 }}>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                              <span className="hg-dm-status-pill hg-pill-system">
                                第 {ver.generation} 代
                              </span>
                              <span className="hg-dm-status-pill hg-pill-neutral">
                                {formatVersionReason(ver.reason)}
                              </span>
                              <span className="hg-tabular-nums" style={{ fontSize: 12.5 }}>
                                {formatBytesHuman(ver.size)} · {formatUnixTime(ver.archivedAt)}
                              </span>
                            </div>
                            <div className="hg-wb-actions" style={{ gap: 6 }}>
                              <button
                                type="button"
                                className="hg-btn hg-btn-sm"
                                disabled={restoreBusy || !ver.available}
                                onClick={() =>
                                  void handleDownloadFile(restoreJob.id, versionsData.relPath, ver.versionId)
                                }
                                data-testid={`pcbackup-download-version-${ver.versionId}`}
                              >
                                下载
                              </button>
                              <button
                                type="button"
                                className="hg-btn hg-btn-sm hg-btn-primary"
                                disabled={restoreBusy || !ver.available}
                                onClick={() =>
                                  void handleRestoreVersion(
                                    restoreJob.id,
                                    versionsData.relPath,
                                    ver.versionId,
                                    'original',
                                  )
                                }
                                data-testid={`pcbackup-restore-original-${ver.versionId}`}
                              >
                                恢复到原路径
                              </button>
                              <button
                                type="button"
                                className="hg-btn hg-btn-sm"
                                disabled={restoreBusy || !ver.available}
                                onClick={() => {
                                  setCustomRestoreRequest({
                                    relPath: versionsData.relPath,
                                    versionId: ver.versionId,
                                  });
                                  void handleBrowseDirectories();
                                }}
                                data-testid={`pcbackup-restore-custom-${ver.versionId}`}
                              >
                                恢复到指定目录…
                              </button>
                            </div>
                          </div>
                        </div>
                      ))
                    )}
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>
        ) : null}
      </HyperGlassModal>

      {customRestoreRequest && restoreJob ? (
        <FolderBrowserModal
          modalId="pcbackup-restore-target-folder-modal"
          title="选择恢复目标 NAS 目录"
          storageLabel="小米 NAS 本地存储池"
          directories={nasDirectories}
          initialPath={restoreJob.nasTargetPath}
          loadingDirectories={loadingDirectories}
          loadError={dirLoadError}
          onBrowseDirectory={(dir) => void handleBrowseDirectories(dir)}
          onCreateSubfolder={handleCreateSubfolder}
          onCancel={() => setCustomRestoreRequest(null)}
          onConfirm={(selectedDir) => {
            const req = customRestoreRequest;
            setCustomRestoreRequest(null);
            void handleRestoreVersion(
              restoreJob.id,
              req.relPath,
              req.versionId,
              'custom',
              selectedDir,
            );
          }}
        />
      ) : null}

      {folderModalOpen ? (
        <FolderBrowserModal
          modalId="pcbackup-nas-folder-modal"
          title="选择小米 NAS 备份目标目录"
          storageLabel="小米 NAS 本地存储池"
          directories={nasDirectories}
          initialPath={nasTargetPath}
          triggerElementId="pcbackup-choose-nas-btn"
          loadingDirectories={loadingDirectories}
          loadError={dirLoadError}
          onBrowseDirectory={(dir) => void handleBrowseDirectories(dir)}
          onCreateSubfolder={handleCreateSubfolder}
          onCancel={() => setFolderModalOpen(false)}
          onConfirm={(selected) => {
            setNasTargetPath(selected);
            createJobValidation.clearFieldError('nasTarget');
            setFolderModalOpen(false);
          }}
        />
      ) : null}

      <ConfirmActionModal {...confirmAction.modalProps} />
    </div>
  );
};
