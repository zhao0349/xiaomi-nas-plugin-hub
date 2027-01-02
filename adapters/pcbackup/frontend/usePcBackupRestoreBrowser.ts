import { useCallback, useState } from 'react';
import {
  buildEndpointUrl,
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../../frontend/src/lib/workbenchClient';
import type {
  PcBackupBrowseEntry,
  PcBackupFileVersionsResponse,
  PcBackupJobItem,
} from './model';
import type { CustomRestoreRequest } from './RestoreBrowserModal';

export interface UsePcBackupRestoreBrowserOptions {
  onJobUpdated: (job: PcBackupJobItem) => void;
  onBrowseDirectories: (parentPath?: string) => void;
  toast: (message: string) => void;
}

export function usePcBackupRestoreBrowser({
  onJobUpdated,
  onBrowseDirectories,
  toast,
}: UsePcBackupRestoreBrowserOptions) {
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
  const [customRestoreRequest, setCustomRestoreRequest] = useState<CustomRestoreRequest | null>(null);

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

  const handleCloseRestoreBrowser = () => {
    if (!restoreBusy) {
      setRestoreJob(null);
      setSelectedFileRelPath(null);
      setVersionsData(null);
      setRestoreActionError(null);
    }
  };

  const handleNavigatePath = (nextPath: string) => {
    if (!restoreJob) return;
    setBrowsePath(nextPath);
    setSelectedFileRelPath(null);
    setVersionsData(null);
    void fetchBrowseDirectory(restoreJob.id, nextPath, includeDeleted);
  };

  const handleToggleIncludeDeleted = (next: boolean) => {
    if (!restoreJob) return;
    setIncludeDeleted(next);
    void fetchBrowseDirectory(restoreJob.id, browsePath, next);
  };

  const handleRefreshBrowse = () => {
    if (!restoreJob) return;
    void fetchBrowseDirectory(restoreJob.id, browsePath, includeDeleted);
  };

  const handleSelectFileVersions = (relPath: string) => {
    if (!restoreJob) return;
    void fetchFileVersions(restoreJob.id, relPath);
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
        onJobUpdated(updatedJob);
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

  const handleOpenCustomRestore = (req: CustomRestoreRequest) => {
    setCustomRestoreRequest(req);
    onBrowseDirectories();
  };

  const handleCancelCustomRestore = () => {
    setCustomRestoreRequest(null);
  };

  return {
    restoreJob,
    browsePath,
    includeDeleted,
    browseEntries,
    browseLoading,
    browseError,
    selectedFileRelPath,
    versionsData,
    versionsLoading,
    restoreBusy,
    restoreActionError,
    customRestoreRequest,
    handleOpenRestoreBrowser,
    handleCloseRestoreBrowser,
    handleNavigatePath,
    handleToggleIncludeDeleted,
    handleRefreshBrowse,
    handleSelectFileVersions,
    handleDownloadFile,
    handleRestoreVersion,
    handleOpenCustomRestore,
    handleCancelCustomRestore,
  };
}
