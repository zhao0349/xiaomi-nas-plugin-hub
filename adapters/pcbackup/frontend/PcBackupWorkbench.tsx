import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import { ConfirmActionModal, useConfirmAction } from '../../../frontend/src/components/ConfirmActionModal';
import {
  getActiveElementInRoot,
  resolveNeighborItemIds,
  scheduleFocusAfterRemoval,
} from '../../../frontend/src/components/useModalKeyboardFocus';
import { FolderBrowserModal } from '../../../frontend/src/components/FolderBrowserModal';
import { useToast } from '../../../frontend/src/components/NotificationCenterProvider';
import { copyTextToClipboard } from '../../../frontend/src/lib/clipboard';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../../../frontend/src/lib/useFormValidation';
import { useVisibilityPolling } from '../../../frontend/src/lib/visibilityPolling';
import { validateHttpsUrl } from '../../../frontend/src/utils/formValidators';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../../frontend/src/lib/workbenchClient';
import type { AdaptivePickerOption } from '../../../frontend/src/lib/pickerState';
import { EMPTY_NAS_DIRECTORIES, mergeDirectoryOptions } from '../../../frontend/src/lib/folderBrowserState';
import type { WebdavSchedule } from '../../../frontend/src/lib/pluginWorkbenches';
import {
  buildDefaultLanHttpsNasUrl,
  DEFAULT_PCBACKUP_RELEASE_INFO,
  DEFAULT_PCBACKUP_RETENTION_POLICY,
  getSelectableDevices,
  getSelectableSourcesForDevice,
  hasActivePcBackupJobs,
  PCBACKUP_JOB_POLL_INTERVAL_MS,
  type PcBackupCompanionReleaseInfo,
  type PcBackupDeviceItem,
  type PcBackupJobItem,
  type PcBackupPairingBundleResult,
  type PcBackupRetentionMode,
  type PcBackupRetentionPolicy,
} from './model';
import {
  buildPcBackupDeviceDisplayLabels,
  formatPcBackupRetentionLabel,
} from './presentationModel';
import { DevicesPanel } from './DevicesPanel';
import { JobCreateWizard, type CreateJobValidationField } from './JobCreateWizard';
import { JobsPanel } from './JobsPanel';
import { PairingModal } from './PairingModal';
import { RetentionPolicyModal, RevokeDeviceModal } from './RetentionAndRevokeModals';
import { RestoreBrowserModal } from './RestoreBrowserModal';
import { usePcBackupRestoreBrowser } from './usePcBackupRestoreBrowser';

export { hasActivePcBackupJobs, PCBACKUP_JOB_POLL_INTERVAL_MS } from './model';

export const PcBackupWorkbench: React.FC = () => {
  const confirmAction = useConfirmAction();
  const [devices, setDevices] = useState<PcBackupDeviceItem[]>([]);
  const [jobs, setJobs] = useState<PcBackupJobItem[]>([]);
  const [nasDirectories, setNasDirectories] = useState<readonly string[]>(EMPTY_NAS_DIRECTORIES);
  const [poolReady, setPoolReady] = useState<boolean>(false);
  const [lanTlsCertSha256, setLanTlsCertSha256] = useState<string>('');
  const [lanTlsPort, setLanTlsPort] = useState<number>(18443);
  const [companionRelease, setCompanionRelease] = useState<PcBackupCompanionReleaseInfo>(
    DEFAULT_PCBACKUP_RELEASE_INFO,
  );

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

  // Retention edit modal state
  const [retentionEditJob, setRetentionEditJob] = useState<PcBackupJobItem | null>(null);
  const [editRetentionMode, setEditRetentionMode] = useState<PcBackupRetentionMode>('off');
  const [editRetentionMaxVersions, setEditRetentionMaxVersions] = useState<number>(10);
  const [editRetentionDays, setEditRetentionDays] = useState<number>(30);
  const [retentionModalBusy, setRetentionModalBusy] = useState<boolean>(false);
  const [retentionModalError, setRetentionModalError] = useState<string | null>(null);

  const [folderModalOpen, setFolderModalOpen] = useState<boolean>(false);
  const [pairingModalOpen, setPairingModalOpen] = useState<boolean>(false);
  const [pairingNasUrl, setPairingNasUrl] = useState<string>(() =>
    buildDefaultLanHttpsNasUrl(
      typeof window !== 'undefined' ? window.location.href : null,
      18443,
    ),
  );
  const [pairingLabel, setPairingLabel] = useState<string>('');
  const [pairingBundleResult, setPairingBundleResult] = useState<PcBackupPairingBundleResult | null>(null);
  const [pairingBusy, setPairingBusy] = useState<boolean>(false);
  const [pairingModalError, setPairingModalError] = useState<string | null>(null);
  const createJobPanelRef = useRef<HTMLElement | null>(null);
  const createJobErrorId = useId();
  const createJobValidation = useFormValidation<CreateJobValidationField>();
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

  const handleRequestDeleteJob = (job: PcBackupJobItem) => {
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

  const restoreBrowser = usePcBackupRestoreBrowser({
    onJobUpdated: (updatedJob) => {
      setJobs((prev) => prev.map((j) => (j.id === updatedJob.id ? updatedJob : j)));
    },
    onBrowseDirectories: (dir) => {
      void handleBrowseDirectories(dir);
    },
    toast,
  });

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

      <DevicesPanel
        devices={devices}
        deviceDisplayLabels={deviceDisplayLabels}
        companionRelease={companionRelease}
        onWindows={onWindows}
        loadingStatus={loadingStatus}
        mutationBusy={mutationBusy}
        onOpenPairing={handleOpenPairingModal}
        onRefresh={() => void fetchLiveStatus()}
        onRequestRevokeDevice={(dev) => {
          setRevokeModalError(null);
          setRevokeTargetDevice(dev);
        }}
      />

      <JobCreateWizard
        panelRef={createJobPanelRef}
        errorId={createJobErrorId}
        validation={createJobValidation}
        deviceOptions={deviceOptions}
        sourceOptions={sourceOptions}
        deviceDisplayLabels={deviceDisplayLabels}
        selectedDeviceId={selectedDeviceId}
        selectedSourceId={selectedSourceId}
        selectedDeviceObj={selectedDeviceObj}
        selectedSourceObj={selectedSourceObj}
        nasTargetPath={nasTargetPath}
        schedule={schedule}
        retentionMode={retentionMode}
        retentionMaxVersions={retentionMaxVersions}
        retentionDays={retentionDays}
        mutationBusy={mutationBusy}
        onSelectDevice={setSelectedDeviceId}
        onSelectSource={setSelectedSourceId}
        onOpenFolderModal={() => {
          setFolderModalOpen(true);
          void handleBrowseDirectories();
        }}
        onChangeSchedule={setSchedule}
        onChangeRetentionMode={setRetentionMode}
        onChangeRetentionMaxVersions={setRetentionMaxVersions}
        onChangeRetentionDays={setRetentionDays}
        onCreateJob={() => void handleCreateJob()}
      />

      <JobsPanel
        jobs={jobs}
        deviceById={deviceById}
        deviceDisplayLabels={deviceDisplayLabels}
        loadingStatus={loadingStatus}
        liveLoaded={liveLoaded}
        poolReady={poolReady}
        mutationBusy={mutationBusy}
        expandedIssuesJobs={expandedIssuesJobs}
        onToggleIssues={(jobId) =>
          setExpandedIssuesJobs((prev) => ({
            ...prev,
            [jobId]: !prev[jobId],
          }))
        }
        onOpenRestoreBrowser={restoreBrowser.handleOpenRestoreBrowser}
        onOpenRetentionModal={handleOpenRetentionModal}
        onJobAction={(jobId, action) => void handleJobAction(jobId, action)}
        onRequestDeleteJob={handleRequestDeleteJob}
      />

      <PairingModal
        isOpen={pairingModalOpen}
        pairingBusy={pairingBusy}
        pairingModalError={pairingModalError}
        pairingErrorId={pairingErrorId}
        pairingFormRef={pairingFormRef}
        pairingTextareaRef={pairingTextareaRef}
        pairingValidation={pairingValidation}
        lanTlsCertSha256={lanTlsCertSha256}
        lanTlsPort={lanTlsPort}
        pairingNasUrl={pairingNasUrl}
        pairingLabel={pairingLabel}
        pairingBundleResult={pairingBundleResult}
        nowSec={nowSec}
        onWindows={onWindows}
        onChangeNasUrl={(value) => {
          setPairingNasUrl(value);
          setPairingModalError(null);
          pairingValidation.clearFieldError('nasUrl');
        }}
        onChangeLabel={(value) => {
          setPairingLabel(value);
          setPairingModalError(null);
        }}
        onGeneratePairing={() => void handleGeneratePairing()}
        onCopyPairingBundle={() => void handleCopyPairingBundle()}
        onClose={() => {
          pairingValidation.reset();
          handleClosePairingModal();
        }}
      />

      <RevokeDeviceModal
        revokeTargetDevice={revokeTargetDevice}
        deviceDisplayLabels={deviceDisplayLabels}
        mutationBusy={mutationBusy}
        revokeModalError={revokeModalError}
        onClose={() => {
          if (!mutationBusy) {
            setRevokeModalError(null);
            setRevokeTargetDevice(null);
          }
        }}
        onConfirmRevoke={() => void handleConfirmRevokeDevice()}
      />

      <RetentionPolicyModal
        retentionEditJob={retentionEditJob}
        editRetentionMode={editRetentionMode}
        editRetentionMaxVersions={editRetentionMaxVersions}
        editRetentionDays={editRetentionDays}
        retentionModalBusy={retentionModalBusy}
        retentionModalError={retentionModalError}
        onChangeMode={setEditRetentionMode}
        onChangeMaxVersions={setEditRetentionMaxVersions}
        onChangeDays={setEditRetentionDays}
        onClose={() => {
          if (!retentionModalBusy) {
            setRetentionModalError(null);
            setRetentionEditJob(null);
          }
        }}
        onSave={() => void handleSaveRetentionPolicy()}
      />

      <RestoreBrowserModal
        restoreJob={restoreBrowser.restoreJob}
        browsePath={restoreBrowser.browsePath}
        includeDeleted={restoreBrowser.includeDeleted}
        browseEntries={restoreBrowser.browseEntries}
        browseLoading={restoreBrowser.browseLoading}
        browseError={restoreBrowser.browseError}
        selectedFileRelPath={restoreBrowser.selectedFileRelPath}
        versionsData={restoreBrowser.versionsData}
        versionsLoading={restoreBrowser.versionsLoading}
        restoreBusy={restoreBrowser.restoreBusy}
        restoreActionError={restoreBrowser.restoreActionError}
        customRestoreRequest={restoreBrowser.customRestoreRequest}
        nasDirectories={nasDirectories}
        loadingDirectories={loadingDirectories}
        dirLoadError={dirLoadError}
        onClose={restoreBrowser.handleCloseRestoreBrowser}
        onNavigatePath={restoreBrowser.handleNavigatePath}
        onToggleIncludeDeleted={restoreBrowser.handleToggleIncludeDeleted}
        onRefreshBrowse={restoreBrowser.handleRefreshBrowse}
        onSelectFileVersions={restoreBrowser.handleSelectFileVersions}
        onDownloadFile={(jobId, relPath, versionId) =>
          void restoreBrowser.handleDownloadFile(jobId, relPath, versionId)
        }
        onRestoreVersion={(jobId, relPath, versionId, targetMode, targetDir) =>
          void restoreBrowser.handleRestoreVersion(jobId, relPath, versionId, targetMode, targetDir)
        }
        onOpenCustomRestore={restoreBrowser.handleOpenCustomRestore}
        onCancelCustomRestore={restoreBrowser.handleCancelCustomRestore}
        onBrowseDirectories={(dir) => void handleBrowseDirectories(dir)}
        onCreateSubfolder={handleCreateSubfolder}
      />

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
