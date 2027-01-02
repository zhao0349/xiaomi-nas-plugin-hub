import { useCallback, useId, useRef, useState } from 'react';
import type { FolderCreateSubfolderResponse } from '../../components/FolderBrowserModal';
import {
  getActiveElementInRoot,
  resolveNeighborItemIds,
  scheduleFocusAfterRemoval,
} from '../../components/useModalKeyboardFocus';
import { EMPTY_NAS_DIRECTORIES } from '../../lib/folderBrowserState';
import {
  CLOUD_SYNC_PROVIDERS,
  type CloudSyncConflictPolicy,
  type CloudSyncDirection,
  type CloudSyncHistoryEntry,
  type CloudSyncProviderId,
  type CloudSyncState,
  type CloudSyncTask,
  type CloudSyncTaskHistoryResponse,
  getActiveAccountTasks,
  normalizeCloudSyncExtensions,
  parseCloudSyncRuleList,
  type WebdavSchedule,
} from '../../lib/pluginWorkbenches';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../../lib/useFormValidation';
import {
  formatBackendUnavailableMessage,
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../lib/workbenchClient';
import { normalizeCloudSyncTaskHistoryPayload } from './presentationModel';
import type { CloudSyncTaskField } from './CloudSyncTaskEditorModal';
import type {
  LiveCloudDirectoriesPayload,
  LiveCloudTaskActionPayload,
} from './types';

export interface UseCloudSyncTaskControllerParams {
  providerId: CloudSyncProviderId;
  state: CloudSyncState;
  sessionEpoch: number;
  mutationBusy: boolean;
  setMutationBusy: React.Dispatch<React.SetStateAction<boolean>>;
  setActionError: React.Dispatch<React.SetStateAction<string | null>>;
  mountedRef: React.MutableRefObject<boolean>;
  containerRef: React.RefObject<HTMLDivElement | null>;
  fetchLiveTasks: (opts?: { advanceStatusSeq?: boolean }) => Promise<CloudSyncTask[] | null>;
  toast: (message: string) => void;
}

export function useCloudSyncTaskController({
  providerId,
  state,
  sessionEpoch,
  mutationBusy,
  setMutationBusy,
  setActionError,
  mountedRef,
  containerRef,
  fetchLiveTasks,
  toast,
}: UseCloudSyncTaskControllerParams) {
  const providerMeta = CLOUD_SYNC_PROVIDERS[providerId];
  const [newTaskModalOpen, setNewTaskModalOpen] = useState<boolean>(false);
  const [editingTaskId, setEditingTaskId] = useState<string | null>(null);
  const [taskModalTriggerId, setTaskModalTriggerId] = useState<string>('cloudsync-open-new-task-btn');
  const [newTaskName, setNewTaskName] = useState<string>(`${providerMeta.providerName}增量同步`);
  const [newTaskDirection, setNewTaskDirection] = useState<CloudSyncDirection>('upload');
  const [newTaskNasPath, setNewTaskNasPath] = useState<string>('');
  const [newTaskCloudPath, setNewTaskCloudPath] = useState<string>('');
  const [newTaskSchedule, setNewTaskSchedule] = useState<WebdavSchedule>('6h');
  const newTaskFormRef = useRef<HTMLDivElement | null>(null);
  const newTaskErrorId = useId();
  const newTaskValidation = useFormValidation<CloudSyncTaskField>();
  const { reset: resetNewTaskValidation } = newTaskValidation;
  const [newTaskConflictPolicy, setNewTaskConflictPolicy] =
    useState<CloudSyncConflictPolicy>('conflict_copy');
  const [newTaskExcludeGlobs, setNewTaskExcludeGlobs] = useState<string>('');
  const [newTaskExcludeExtensions, setNewTaskExcludeExtensions] = useState<string>('');
  const [newTaskMaxFileSizeMb, setNewTaskMaxFileSizeMb] = useState<string>('0');
  const [newTaskUploadLimitKbps, setNewTaskUploadLimitKbps] = useState<string>('0');
  const [newTaskDownloadLimitKbps, setNewTaskDownloadLimitKbps] = useState<string>('0');

  const [historyModalTask, setHistoryModalTask] = useState<CloudSyncTask | null>(null);
  const [historyModalTriggerId, setHistoryModalTriggerId] = useState<string>('');
  const [historyEntries, setHistoryEntries] = useState<CloudSyncHistoryEntry[]>([]);
  const [historyPage, setHistoryPage] = useState<number>(1);
  const [historyTotal, setHistoryTotal] = useState<number>(0);
  const [historyTotalPages, setHistoryTotalPages] = useState<number>(1);
  const [historyLoading, setHistoryLoading] = useState<boolean>(false);
  const [historyError, setHistoryError] = useState<string | null>(null);

  const [folderPickerOpen, setFolderPickerOpen] = useState<boolean>(false);
  const [nasDirectories, setNasDirectories] = useState<readonly string[]>(EMPTY_NAS_DIRECTORIES);
  const [loadingDirectories, setLoadingDirectories] = useState<boolean>(false);
  const [dirLoadError, setDirLoadError] = useState<string | null>(null);

  const dirBrowseControllerRef = useRef<AbortController | null>(null);
  const dirBrowseSeqRef = useRef<number>(0);
  const historyControllerRef = useRef<AbortController | null>(null);
  const historySeqRef = useRef<number>(0);

  const invalidatePendingDirBrowse = useCallback(() => {
    dirBrowseSeqRef.current += 1;
    dirBrowseControllerRef.current?.abort();
    dirBrowseControllerRef.current = null;
    setLoadingDirectories(false);
  }, []);

  const resetForProviderChange = useCallback(() => {
    setNewTaskModalOpen(false);
    setEditingTaskId(null);
    setNewTaskName(`${providerMeta.providerName}增量同步`);
    setNewTaskDirection('upload');
    setNewTaskNasPath('');
    setNewTaskCloudPath('');
    setNewTaskSchedule('6h');
    setNewTaskConflictPolicy('conflict_copy');
    setNewTaskExcludeGlobs('');
    setNewTaskExcludeExtensions('');
    setNewTaskMaxFileSizeMb('0');
    setNewTaskUploadLimitKbps('0');
    setNewTaskDownloadLimitKbps('0');
    resetNewTaskValidation();
    setHistoryModalTask(null);
    setHistoryEntries([]);
    setHistoryError(null);
    setFolderPickerOpen(false);
    setNasDirectories(EMPTY_NAS_DIRECTORIES);
    setDirLoadError(null);
    invalidatePendingDirBrowse();
    historySeqRef.current += 1;
    historyControllerRef.current?.abort();
    historyControllerRef.current = null;
  }, [invalidatePendingDirBrowse, providerMeta.providerName, resetNewTaskValidation]);

  const abortAllTaskRequests = useCallback(() => {
    dirBrowseControllerRef.current?.abort();
    dirBrowseControllerRef.current = null;
    historyControllerRef.current?.abort();
    historyControllerRef.current = null;
  }, []);

  const handleCloseNewTaskModal = () => {
    if (mutationBusy || folderPickerOpen) {
      return;
    }
    newTaskValidation.reset();
    setEditingTaskId(null);
    setNewTaskModalOpen(false);
  };

  const handleOpenCreateTaskModal = () => {
    setEditingTaskId(null);
    setTaskModalTriggerId('cloudsync-open-new-task-btn');
    setNewTaskName(`${providerMeta.providerName}增量同步`);
    setNewTaskDirection('upload');
    setNewTaskNasPath((prev) => prev || nasDirectories[0] || '');
    setNewTaskCloudPath('');
    setNewTaskSchedule('6h');
    setNewTaskConflictPolicy('conflict_copy');
    setNewTaskExcludeGlobs('');
    setNewTaskExcludeExtensions('');
    setNewTaskMaxFileSizeMb('0');
    setNewTaskUploadLimitKbps('0');
    setNewTaskDownloadLimitKbps('0');
    newTaskValidation.reset();
    setNewTaskModalOpen(true);
  };

  const handleOpenEditTaskModal = (task: CloudSyncTask) => {
    setEditingTaskId(task.id);
    setTaskModalTriggerId(`cloudsync-task-edit-${task.id}`);
    setNewTaskName(task.name);
    setNewTaskDirection(task.direction);
    setNewTaskNasPath(task.nasPath);
    setNewTaskCloudPath(task.cloudPath);
    setNewTaskSchedule(task.schedule);
    setNewTaskConflictPolicy(task.conflictPolicy ?? 'conflict_copy');
    setNewTaskExcludeGlobs((task.filters?.excludeGlobs ?? []).join('\n'));
    setNewTaskExcludeExtensions((task.filters?.excludeExtensions ?? []).join(', '));
    const maxBytes = task.filters?.maxFileSizeBytes ?? 0;
    setNewTaskMaxFileSizeMb(maxBytes > 0 ? String(Math.round((maxBytes / (1024 * 1024)) * 100) / 100) : '0');
    setNewTaskUploadLimitKbps(String(task.uploadLimitKbps ?? 0));
    setNewTaskDownloadLimitKbps(String(task.downloadLimitKbps ?? 0));
    newTaskValidation.reset();
    setNewTaskModalOpen(true);
  };

  const fetchTaskHistory = useCallback(
    async (taskId: string, page: number) => {
      const ctx = resolveWorkbenchRuntimeContext(providerId);
      if (!ctx) {
        setHistoryError(formatBackendUnavailableMessage('读取传输历史'));
        return;
      }
      historyControllerRef.current?.abort();
      const controller = new AbortController();
      historyControllerRef.current = controller;
      const seq = ++historySeqRef.current;
      setHistoryLoading(true);
      setHistoryError(null);
      try {
        const qs = `?taskId=${encodeURIComponent(taskId)}&page=${page}&pageSize=20`;
        const res = await workbenchApiGet<CloudSyncTaskHistoryResponse>(
          ctx,
          `/api/tasks/history${qs}`,
          { signal: controller.signal },
        );
        if (controller.signal.aborted || seq !== historySeqRef.current || !mountedRef.current) {
          return;
        }
        const normalized = res.ok ? normalizeCloudSyncTaskHistoryPayload(res.data, page) : null;
        if (!normalized) {
          setHistoryError(res.error ?? '读取传输历史失败。');
          return;
        }
        setHistoryEntries(normalized.entries);
        setHistoryPage(normalized.page);
        setHistoryTotal(normalized.total);
        setHistoryTotalPages(normalized.totalPages);
      } finally {
        if (historyControllerRef.current === controller) {
          historyControllerRef.current = null;
        }
        if (seq === historySeqRef.current && mountedRef.current) {
          setHistoryLoading(false);
        }
      }
    },
    [mountedRef, providerId],
  );

  const handleOpenHistoryModal = (task: CloudSyncTask) => {
    setHistoryModalTask(task);
    setHistoryModalTriggerId(`cloudsync-task-history-${task.id}`);
    setHistoryEntries([]);
    setHistoryPage(1);
    setHistoryTotal(0);
    setHistoryTotalPages(1);
    setHistoryError(null);
    void fetchTaskHistory(task.id, 1);
  };

  const handleCloseHistoryModal = () => {
    historyControllerRef.current?.abort();
    historyControllerRef.current = null;
    setHistoryModalTask(null);
    setHistoryError(null);
  };

  const handleSaveSyncTask = async () => {
    if (mutationBusy) {
      return;
    }
    newTaskValidation.setFieldErrors({}, null, false);
    if (!state.activeAccount) {
      newTaskValidation.setFormError('请先连接云盘账号后再保存同步任务。');
      return;
    }
    if (!newTaskName.trim()) {
      const msg = '请填写同步任务名称。';
      newTaskValidation.setFieldErrors({ name: msg }, null, true);
      scheduleFocusFirstInvalidField(() => newTaskFormRef.current);
      return;
    }
    if (!newTaskNasPath.trim() || !newTaskCloudPath.trim()) {
      const msg = '请完整填写 NAS 目录与网盘远端目录。';
      newTaskValidation.setFieldErrors(
        {
          ...(!newTaskNasPath.trim() ? { nasPath: msg } : {}),
          ...(!newTaskCloudPath.trim() ? { cloudPath: msg } : {}),
        },
        null,
        true,
      );
      scheduleFocusFirstInvalidField(() => newTaskFormRef.current);
      return;
    }
    const maxFileSizeMbNum = Number(newTaskMaxFileSizeMb.trim() || '0');
    const uploadLimitNum = Number(newTaskUploadLimitKbps.trim() || '0');
    const downloadLimitNum = Number(newTaskDownloadLimitKbps.trim() || '0');
    const maxFileSizeInvalid = !Number.isFinite(maxFileSizeMbNum) || maxFileSizeMbNum < 0;
    const uploadLimitInvalid = !Number.isFinite(uploadLimitNum) || uploadLimitNum < 0;
    const downloadLimitInvalid = !Number.isFinite(downloadLimitNum) || downloadLimitNum < 0;
    if (maxFileSizeInvalid || uploadLimitInvalid || downloadLimitInvalid) {
      const msg = '单文件大小上限与限速数值须为大于等于 0 的有效数字（0 表示不限）。';
      newTaskValidation.setFieldErrors(
        {
          ...(maxFileSizeInvalid ? { maxFileSize: msg } : {}),
          ...(uploadLimitInvalid ? { uploadLimit: msg } : {}),
          ...(downloadLimitInvalid ? { downloadLimit: msg } : {}),
        },
        null,
        true,
      );
      scheduleFocusFirstInvalidField(() => newTaskFormRef.current);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      newTaskValidation.setFormError(
        formatBackendUnavailableMessage(
          `${editingTaskId ? '更新' : '创建'}${providerMeta.providerName}同步任务`,
        ),
      );
      return;
    }
    const filtersPayload = {
      excludeGlobs: parseCloudSyncRuleList(newTaskExcludeGlobs),
      excludeExtensions: normalizeCloudSyncExtensions(newTaskExcludeExtensions),
      maxFileSizeBytes: Math.round(maxFileSizeMbNum * 1024 * 1024),
    };
    const commonPayload = {
      name: newTaskName.trim(),
      direction: newTaskDirection,
      nasPath: newTaskNasPath.trim(),
      cloudPath: newTaskCloudPath.trim(),
      schedule: newTaskSchedule,
      conflictPolicy: newTaskConflictPolicy,
      filters: filtersPayload,
      uploadLimitKbps: Math.round(uploadLimitNum),
      downloadLimitKbps: Math.round(downloadLimitNum),
      expectedAccountId: state.activeAccount.accountId,
      expectedSessionEpoch: sessionEpoch,
    };
    setMutationBusy(true);
    try {
      const endpoint = editingTaskId ? '/api/tasks/update' : '/api/tasks';
      const payload = editingTaskId ? { ...commonPayload, taskId: editingTaskId } : commonPayload;
      const res = await workbenchApiPost<LiveCloudTaskActionPayload>(ctx, endpoint, payload);
      if (!mountedRef.current) return;
      if (!res.ok || !res.data || res.data.ok !== true) {
        newTaskValidation.setFormError(
          res.error ?? `${editingTaskId ? '更新' : '创建'}${providerMeta.providerName}同步任务失败。`,
        );
        return;
      }
      const savedName = newTaskName.trim();
      const wasEditing = Boolean(editingTaskId);
      newTaskValidation.reset();
      setEditingTaskId(null);
      setNewTaskModalOpen(false);
      await fetchLiveTasks({ advanceStatusSeq: true });
      toast(wasEditing ? `已更新同步任务「${savedName}」` : `已创建同步任务「${savedName}」`);
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const handleTaskAction = async (
    taskId: string,
    action: 'pause' | 'resume' | 'run_now' | 'delete',
  ): Promise<string | null> => {
    if (!state.activeAccount || mutationBusy) {
      return null;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      return formatBackendUnavailableMessage('更新同步任务');
    }
    const originEl = action === 'delete' ? getActiveElementInRoot(containerRef.current) : null;
    const candidateIds =
      action === 'delete'
        ? [
            ...resolveNeighborItemIds(getActiveAccountTasks(state), taskId).map(
              (id) => `cloudsync-task-delete-${id}`,
            ),
            'cloudsync-open-new-task-btn',
          ]
        : [];
    setMutationBusy(true);
    setActionError(null);
    try {
      const res = await workbenchApiPost<LiveCloudTaskActionPayload>(ctx, '/api/tasks/action', {
        taskId,
        action,
        expectedAccountId: state.activeAccount.accountId,
        expectedSessionEpoch: sessionEpoch,
      });
      if (!mountedRef.current) return null;
      if (!res.ok || !res.data || res.data.ok !== true) {
        const errMsg = res.error ?? '更新同步任务失败。';
        setActionError(errMsg);
        return errMsg;
      }
      await fetchLiveTasks({ advanceStatusSeq: true });
      const labelMap: Record<typeof action, string> = {
        pause: '已暂停同步任务',
        resume: '已恢复同步任务',
        run_now: '已触发立即同步',
        delete: '已删除同步任务',
      };
      toast(labelMap[action]);
      if (action === 'delete' && mountedRef.current) {
        scheduleFocusAfterRemoval(containerRef.current, candidateIds, originEl);
      }
      return null;
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const handleBrowseNasDirectory = async (dirPath: string) => {
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      return;
    }
    dirBrowseControllerRef.current?.abort();
    const controller = new AbortController();
    dirBrowseControllerRef.current = controller;
    const seq = ++dirBrowseSeqRef.current;
    setLoadingDirectories(true);
    setDirLoadError(null);
    try {
      const qs = dirPath ? `?parent=${encodeURIComponent(dirPath)}` : '';
      const res = await workbenchApiGet<LiveCloudDirectoriesPayload>(ctx, `/api/directories${qs}`, {
        signal: controller.signal,
      });
      if (controller.signal.aborted || seq !== dirBrowseSeqRef.current || !mountedRef.current) {
        return;
      }
      if (!res.ok || !res.data || res.data.ok !== true) {
        if (res.errorCode !== 'ABORTED') {
          setDirLoadError(res.error ?? '读取 NAS 目录失败');
        }
        return;
      }
      const fetched = Array.isArray(res.data.directories)
        ? res.data.directories.filter((d): d is string => typeof d === 'string' && d.trim().length > 0)
        : [];
      setNasDirectories((prev) => Array.from(new Set([...prev, ...fetched])));
    } finally {
      if (dirBrowseControllerRef.current === controller) {
        dirBrowseControllerRef.current = null;
      }
      if (seq === dirBrowseSeqRef.current && mountedRef.current) {
        setLoadingDirectories(false);
      }
    }
  };

  const handleCreateNasSubfolder = async (
    parentPath: string,
    name: string,
  ): Promise<FolderCreateSubfolderResponse> => {
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      return { ok: false, error: '缺少真实云同步后端会话上下文。' };
    }
    const res = await workbenchApiPost<LiveCloudDirectoriesPayload>(
      ctx,
      '/api/directories/mkdir',
      { parentPath, name },
    );
    if (!res.ok || !res.data || res.data.ok !== true) {
      return { ok: false, error: res.error ?? '创建子目录失败。' };
    }
    const createdPath = typeof res.data.path === 'string' ? res.data.path : undefined;
    const updatedDirs = Array.isArray(res.data.directories)
      ? res.data.directories.filter((d): d is string => typeof d === 'string' && d.trim().length > 0)
      : [];
    const merged = Array.from(
      new Set([...nasDirectories, ...updatedDirs, ...(createdPath ? [createdPath] : [])]),
    );
    setNasDirectories(merged);
    return { ok: true, path: createdPath, directories: merged };
  };

  return {
    newTaskModalOpen,
    editingTaskId,
    taskModalTriggerId,
    newTaskName,
    setNewTaskName,
    newTaskDirection,
    setNewTaskDirection,
    newTaskNasPath,
    setNewTaskNasPath,
    newTaskCloudPath,
    setNewTaskCloudPath,
    newTaskSchedule,
    setNewTaskSchedule,
    newTaskFormRef,
    newTaskErrorId,
    newTaskValidation,
    newTaskConflictPolicy,
    setNewTaskConflictPolicy,
    newTaskExcludeGlobs,
    setNewTaskExcludeGlobs,
    newTaskExcludeExtensions,
    setNewTaskExcludeExtensions,
    newTaskMaxFileSizeMb,
    setNewTaskMaxFileSizeMb,
    newTaskUploadLimitKbps,
    setNewTaskUploadLimitKbps,
    newTaskDownloadLimitKbps,
    setNewTaskDownloadLimitKbps,
    historyModalTask,
    historyModalTriggerId,
    historyEntries,
    historyPage,
    historyTotal,
    historyTotalPages,
    historyLoading,
    historyError,
    folderPickerOpen,
    setFolderPickerOpen,
    nasDirectories,
    setNasDirectories,
    loadingDirectories,
    dirLoadError,
    invalidatePendingDirBrowse,
    resetForProviderChange,
    abortAllTaskRequests,
    handleCloseNewTaskModal,
    handleOpenCreateTaskModal,
    handleOpenEditTaskModal,
    fetchTaskHistory,
    handleOpenHistoryModal,
    handleCloseHistoryModal,
    handleSaveSyncTask,
    handleTaskAction,
    handleBrowseNasDirectory,
    handleCreateNasSubfolder,
  };
}
