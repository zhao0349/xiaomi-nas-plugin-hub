import type React from 'react';
import type { FolderCreateSubfolderResponse } from '../../components/FolderBrowserModal';
import { copyTextToClipboard } from '../../lib/clipboard';
import {
  scheduleFocusFirstInvalidField,
  type useFormValidation,
} from '../../lib/useFormValidation';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../lib/workbenchClient';
import { validateDownloadUri } from '../../utils/formValidators';
import {
  DOWNLOAD_TORRENT_SUBMIT_CHUNK_SIZE,
  DOWNLOAD_URI_SUBMIT_CHUNK_SIZE,
  MAX_DOWNLOAD_BATCH_ITEMS,
  type DownloadBatchCreatePayloadLike,
  type DownloadBulkActionChunkPayload,
  type DownloadTorrentSubmissionItem,
  type UnconfirmedDownloadSubmitItem,
  computeSettledDownloadUris,
  executeBatchDownloadSubmission,
  executeBulkDownloadActionBatches,
  isDownloadTransportUncertain,
  mergeUnconfirmedDownloadItems,
  parseBatchDownloadUris,
  reconcileUnconfirmedDownloadItemsAfterRefresh,
  recordConfirmedTaskIdsOnUnconfirmedItems,
  removeSettledDownloadUrisFromInput,
} from './batchModel';
import {
  type DownloadOrphanTaskItem,
  type DownloadTaskItem,
  formatDownloadDeleteNotice,
  formatDownloadOrphanClearNotice,
  inferDownloadTaskName,
  normalizeDownloadOrphanTasks,
  resolveDownloadDeleteModalModel,
  resolveDownloadTaskCardModel,
  stepSpeedLimitValue,
} from './model';
import {
  type DownloadSpeedStatusSnapshot,
  hourGridToScheduleWindows,
  mergeDownloadSpeedStatusSnapshot,
} from './speedScheduleModel';
import {
  type DownloadProviderId,
  type LiveDownloadActionPayload,
  type LiveDownloadDirectoriesPayload,
  type LiveDownloadOrphanClearPayload,
  type LiveDownloadSchedulePayload,
  readFileAsBase64,
} from './types';

export interface UseDownloadTaskActionsParams {
  providerId: DownloadProviderId;
  tasks: DownloadTaskItem[];
  pausableVisibleIds: string[];
  resumableVisibleIds: string[];
  liveLoaded: boolean;
  loadingStatus: boolean;
  mutationBusy: boolean;
  downloadLimitMib: number;
  uploadLimitMib: number;
  scheduleDraftEnabled: boolean;
  scheduleDraftAltDl: number;
  scheduleDraftAltUl: number;
  scheduleDraftGrid: boolean[][];
  deleteModalTask: DownloadTaskItem | null;
  deleteWithFilesChecked: boolean;
  magnetOrUrl: string;
  selectedTorrents: DownloadTorrentSubmissionItem<File>[];
  unconfirmedSubmitItems: UnconfirmedDownloadSubmitItem[];
  savePath: string;
  nasDirectories: readonly string[];
  newTaskFormRef: React.RefObject<HTMLDivElement | null>;
  newTaskValidation: ReturnType<typeof useFormValidation<'url' | 'savePath'>>;
  torrentSeqRef: React.MutableRefObject<number>;
  torrentFileInputRef: React.RefObject<HTMLInputElement | null>;
  dirBrowseControllerRef: React.MutableRefObject<AbortController | null>;
  dirBrowseSeqRef: React.MutableRefObject<number>;
  mountedRef: React.RefObject<boolean>;
  beginMutation: () => void;
  setMutationBusy: React.Dispatch<React.SetStateAction<boolean>>;
  setNotice: (msg: string | null) => void;
  setTasks: React.Dispatch<React.SetStateAction<DownloadTaskItem[]>>;
  setOrphanTasks: React.Dispatch<React.SetStateAction<DownloadOrphanTaskItem[]>>;
  setSpeedStatus: React.Dispatch<React.SetStateAction<DownloadSpeedStatusSnapshot>>;
  setScheduleModalOpen: React.Dispatch<React.SetStateAction<boolean>>;
  setScheduleModalError: React.Dispatch<React.SetStateAction<string | null>>;
  setNewTaskModalOpen: React.Dispatch<React.SetStateAction<boolean>>;
  setMagnetOrUrl: React.Dispatch<React.SetStateAction<string>>;
  setSelectedTorrents: React.Dispatch<React.SetStateAction<DownloadTorrentSubmissionItem<File>[]>>;
  setUnconfirmedSubmitItems: React.Dispatch<React.SetStateAction<UnconfirmedDownloadSubmitItem[]>>;
  setDeleteModalTask: React.Dispatch<React.SetStateAction<DownloadTaskItem | null>>;
  setDeleteTaskError: React.Dispatch<React.SetStateAction<string | null>>;
  setNasDirectories: React.Dispatch<React.SetStateAction<readonly string[]>>;
  setLoadingDirectories: React.Dispatch<React.SetStateAction<boolean>>;
  setDirLoadError: React.Dispatch<React.SetStateAction<string | null>>;
  fetchLiveStatus: (onTasksLoaded?: (loadedTasks: DownloadTaskItem[]) => void) => Promise<boolean>;
}

export function useDownloadTaskActions(params: UseDownloadTaskActionsParams) {
  const {
    providerId,
    tasks,
    pausableVisibleIds,
    resumableVisibleIds,
    liveLoaded,
    loadingStatus,
    mutationBusy,
    downloadLimitMib,
    uploadLimitMib,
    scheduleDraftEnabled,
    scheduleDraftAltDl,
    scheduleDraftAltUl,
    scheduleDraftGrid,
    deleteModalTask,
    deleteWithFilesChecked,
    magnetOrUrl,
    selectedTorrents,
    unconfirmedSubmitItems,
    savePath,
    nasDirectories,
    newTaskFormRef,
    newTaskValidation,
    torrentSeqRef,
    torrentFileInputRef,
    dirBrowseControllerRef,
    dirBrowseSeqRef,
    mountedRef,
    beginMutation,
    setMutationBusy,
    setNotice,
    setTasks,
    setOrphanTasks,
    setSpeedStatus,
    setScheduleModalOpen,
    setScheduleModalError,
    setNewTaskModalOpen,
    setMagnetOrUrl,
    setSelectedTorrents,
    setUnconfirmedSubmitItems,
    setDeleteModalTask,
    setDeleteTaskError,
    setNasDirectories,
    setLoadingDirectories,
    setDirLoadError,
    fetchLiveStatus,
  } = params;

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
      const res = await workbenchApiGet<LiveDownloadDirectoriesPayload>(ctx, `/api/directories${qs}`, {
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
      return { ok: false, error: '缺少真实下载后端会话上下文。' };
    }
    const res = await workbenchApiPost<LiveDownloadDirectoriesPayload>(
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

  const handleBulkTaskAction = async (action: 'pause' | 'resume') => {
    if (mutationBusy) return;
    const targetIds = [...(action === 'pause' ? pausableVisibleIds : resumableVisibleIds)];
    if (targetIds.length === 0) {
      setNotice(action === 'pause' ? '当前列表中没有可暂停的任务。' : '当前列表中没有可继续的任务。');
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice('缺少下载后端会话上下文，无法执行批量操作。');
      return;
    }
    beginMutation();
    try {
      const result = await executeBulkDownloadActionBatches({
        taskIds: targetIds,
        chunkSize: MAX_DOWNLOAD_BATCH_ITEMS,
        sendBatch: (chunkIds) =>
          workbenchApiPost<DownloadBulkActionChunkPayload>(ctx, '/api/tasks/bulk-action', {
            taskIds: chunkIds,
            action,
          }),
        onChunkConfirmed: (updatedChunk) => {
          if (!mountedRef.current || updatedChunk.length === 0) return;
          const byId = new Map(updatedChunk.map((item) => [item.id, item]));
          setTasks((prev) => prev.map((item) => byId.get(item.id) ?? item));
        },
      });
      if (!mountedRef.current) return;
      const verb = action === 'pause' ? '暂停' : '继续';
      if (result.unconfirmedCount > 0) {
        const parts = [`已确认 ${result.succeededCount} 个`];
        if (result.failedCount > 0) parts.push(`失败 ${result.failedCount} 个`);
        parts.push(`${result.unconfirmedCount} 个待核实`);
        if (result.unsubmittedCount > 0) parts.push(`${result.unsubmittedCount} 个未提交`);
        setNotice(`批量${verb}连接中断：${parts.join('，')}，请刷新状态核实。`);
      } else if (result.failedCount > 0) {
        setNotice(
          result.succeededCount > 0
            ? `批量${verb}完成：成功 ${result.succeededCount} 个，失败 ${result.failedCount} 个`
            : result.firstError ?? `批量${verb}失败（共 ${result.failedCount} 个）。`,
        );
      } else {
        setNotice(`已批量${verb} ${result.succeededCount} 个下载任务`);
      }
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const handleSaveSchedule = async () => {
    if (mutationBusy) return;
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setScheduleModalError('缺少下载后端会话上下文，无法保存定时限速计划。');
      return;
    }
    const windows = hourGridToScheduleWindows(scheduleDraftGrid);
    beginMutation();
    setScheduleModalError(null);
    try {
      const res = await workbenchApiPost<LiveDownloadSchedulePayload>(ctx, '/api/limits/schedule', {
        enabled: scheduleDraftEnabled,
        altDownloadLimitMib: scheduleDraftAltDl,
        altUploadLimitMib: scheduleDraftAltUl,
        windows,
      });
      if (!mountedRef.current) return;
      if (!res.ok || !res.data || res.data.ok !== true) {
        setScheduleModalError(res.error ?? '保存每周限速计划失败。');
        return;
      }
      setSpeedStatus((prev) => mergeDownloadSpeedStatusSnapshot(prev, res.data));
      setScheduleModalOpen(false);
      setNotice(
        scheduleDraftEnabled
          ? `已启用每周定时限速（备用 ${scheduleDraftAltDl} / ${scheduleDraftAltUl} MiB/s）`
          : '已关闭每周定时限速，恢复默认限速',
      );
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  const handleStepDownloadLimit = async (delta: number) => {
    if (!liveLoaded) {
      setNotice('尚未读取到真实下载引擎限速状态，请先刷新状态。');
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice('缺少下载后端会话上下文，无法保存全局下载限速。');
      return;
    }
    const nextVal = stepSpeedLimitValue(downloadLimitMib, delta, 5, 500);
    beginMutation();
    const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/limits', {
      downloadLimitMib: nextVal,
    });
    setMutationBusy(false);
    if (!res.ok || !res.data || res.data.ok !== true) {
      setNotice(res.error ?? '调整全局下载限速失败。');
      return;
    }
    const confirmed = res.data.speedLimits?.downloadLimitMib ?? nextVal;
    setSpeedStatus((prev) =>
      mergeDownloadSpeedStatusSnapshot(prev, {
        speedLimits: { downloadLimitMib: confirmed, uploadLimitMib: prev.uploadLimitMib },
      }),
    );
    setNotice(`已将全局下载限速调整为 ${confirmed} MiB/s`);
  };

  const handleStepUploadLimit = async (delta: number) => {
    if (!liveLoaded) {
      setNotice('尚未读取到真实下载引擎限速状态，请先刷新状态。');
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice('缺少下载后端会话上下文，无法保存全局上传限速。');
      return;
    }
    const nextVal = stepSpeedLimitValue(uploadLimitMib, delta, 1, 200);
    beginMutation();
    const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/limits', {
      uploadLimitMib: nextVal,
    });
    setMutationBusy(false);
    if (!res.ok || !res.data || res.data.ok !== true) {
      setNotice(res.error ?? '调整全局上传限速失败。');
      return;
    }
    const confirmed = res.data.speedLimits?.uploadLimitMib ?? nextVal;
    setSpeedStatus((prev) =>
      mergeDownloadSpeedStatusSnapshot(prev, {
        speedLimits: { downloadLimitMib: prev.downloadLimitMib, uploadLimitMib: confirmed },
      }),
    );
    setNotice(`已将全局上传限速调整为 ${confirmed} MiB/s`);
  };

  const handleTogglePauseResume = async (taskId: string) => {
    const target = tasks.find((t) => t.id === taskId);
    if (!target) return;
    const { primaryToggleAction, primaryToggleLabel } = resolveDownloadTaskCardModel(target, providerId);
    if (!primaryToggleAction) return;
    const actionText = `${primaryToggleLabel}任务`;
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setNotice('缺少下载后端会话上下文，无法操作下载任务。');
      return;
    }
    beginMutation();
    const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/tasks/action', {
      taskId,
      action: primaryToggleAction,
      deleteWithFiles: false,
    });
    setMutationBusy(false);
    if (!res.ok || !res.data || res.data.ok !== true) {
      setNotice(res.error ?? `${actionText}失败。`);
      return;
    }
    const updated = res.data.task;
    if (updated) {
      setTasks((prev) => prev.map((item) => (item.id === taskId ? updated : item)));
    }
    setNotice(`已${actionText}「${target.name}」`);
  };

  const handleConfirmDeleteTask = async () => {
    const target = deleteModalTask;
    if (!target) return;
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      setDeleteTaskError('缺少下载后端会话上下文，无法删除下载任务。');
      return;
    }
    beginMutation();
    setDeleteTaskError(null);
    const deleteWithFiles = deleteWithFilesChecked;
    const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/tasks/action', {
      taskId: target.id,
      action: 'delete',
      deleteWithFiles,
      expectedCompleted: resolveDownloadDeleteModalModel(target).isCompleted,
    });
    setMutationBusy(false);
    if (!res.ok || !res.data || res.data.ok !== true) {
      if (res.errorCode === 'DELETE_SCOPE_CHANGED') {
        setDeleteModalTask(null);
        setNotice(res.error ?? '下载状态已变化，请重新打开删除确认。');
        await fetchLiveStatus();
        return;
      }
      setDeleteTaskError(res.error ?? '删除下载任务失败。');
      return;
    }
    setTasks((prev) => prev.filter((item) => item.id !== target.id));
    setDeleteModalTask(null);
    setDeleteTaskError(null);
    setNotice(
      formatDownloadDeleteNotice(target, {
        deleteWithFiles,
        deferredEngineCancel: Boolean(res.data.deferredEngineCancel),
        deferredFileCleanup: Boolean(res.data.deferredFileCleanup),
        fileCleanupSkipped: res.data.fileCleanupSkipped,
        unverifiedFilesKept: res.data.unverifiedFilesKept,
      }),
    );
  };

  const handleClearOrphanTasks = async (): Promise<string | null> => {
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      const errMsg = '缺少下载后端会话上下文，无法清除引擎残留任务。';
      setNotice(errMsg);
      return errMsg;
    }
    beginMutation();
    try {
      const res = await workbenchApiPost<LiveDownloadOrphanClearPayload>(
        ctx,
        '/api/tasks/orphans/clear',
        { deleteTempFiles: true },
      );
      if (!res.ok || !res.data || res.data.ok !== true) {
        const errMsg = res.error ?? '清除下载引擎残留任务失败。';
        setNotice(errMsg);
        return errMsg;
      }
      setOrphanTasks(normalizeDownloadOrphanTasks(res.data.orphanTasks));
      setNotice(
        formatDownloadOrphanClearNotice({
          clearedCount: res.data.clearedCount,
          cleanedFilesCount: res.data.cleanedFilesCount,
          tempCleanupSkipped: res.data.tempCleanupSkipped,
        }),
      );
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  const handleCopyTaskLink = async (task: DownloadTaskItem, sourceUri: string | null) => {
    if (!sourceUri) {
      setNotice(`任务「${task.name}」未记录原始下载链接。`);
      return;
    }
    const copied = await copyTextToClipboard(sourceUri);
    if (copied) {
      setNotice(`已复制「${task.name}」的下载链接`);
    } else {
      setNotice(`当前环境不支持一键写入剪贴板，请鼠标悬浮或手动复制「${task.name}」的下载链接。`);
    }
  };

  const handleSelectTorrentFiles = (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return;
    const incoming = Array.from(fileList);
    newTaskValidation.clearFieldError('url');
    setSelectedTorrents((prev) => {
      const merged = [...prev];
      const existingKeys = new Set(
        prev.map((item) => `${item.file.name}:${item.file.size}:${item.file.lastModified}`),
      );
      for (const file of incoming) {
        if (!file.name.toLowerCase().endsWith('.torrent')) {
          newTaskValidation.setFormError(`仅支持选择 .torrent 种子文件，已忽略「${file.name}」。`);
          continue;
        }
        const key = `${file.name}:${file.size}:${file.lastModified}`;
        if (existingKeys.has(key)) continue;
        if (merged.length >= MAX_DOWNLOAD_BATCH_ITEMS) {
          newTaskValidation.setFormError(`单次最多支持上传 ${MAX_DOWNLOAD_BATCH_ITEMS} 个 .torrent 种子文件。`);
          break;
        }
        existingKeys.add(key);
        torrentSeqRef.current += 1;
        merged.push({ id: `torrent-${torrentSeqRef.current}`, name: file.name, file });
      }
      return merged;
    });
    if (torrentFileInputRef.current) {
      torrentFileInputRef.current.value = '';
    }
  };

  const handleRefreshUnconfirmedItems = async () => {
    if (loadingStatus || mutationBusy) return;
    let loadedTasks: DownloadTaskItem[] = [];
    const ok = await fetchLiveStatus((nextTasks) => {
      loadedTasks = nextTasks;
    });
    if (!mountedRef.current) return;
    if (!ok) {
      newTaskValidation.setFormError('刷新任务列表失败，待核实项目已保留，请检查连接后重试核实。');
      return;
    }
    newTaskValidation.setFormError(null);
    setUnconfirmedSubmitItems((prev) =>
      reconcileUnconfirmedDownloadItemsAfterRefresh(prev, true, loadedTasks),
    );
  };

  const handleAddDownloadTask = async () => {
    if (mutationBusy) return;
    newTaskValidation.setFieldErrors({}, null, false);
    const uris = parseBatchDownloadUris(magnetOrUrl);
    const torrentSnapshot = [...selectedTorrents];
    const existingUnconfirmedCount = unconfirmedSubmitItems.length;
    const knownTaskIds = new Set(tasks.map((item) => item.id));
    if (uris.length === 0 && torrentSnapshot.length === 0) {
      newTaskValidation.setFieldErrors(
        { url: '请输入至少一条下载链接，或选择本地 .torrent 种子文件。' },
        null,
        true,
      );
      scheduleFocusFirstInvalidField(() => newTaskFormRef.current);
      return;
    }
    if (uris.length > MAX_DOWNLOAD_BATCH_ITEMS) {
      newTaskValidation.setFieldErrors(
        { url: `单次最多支持批量添加 ${MAX_DOWNLOAD_BATCH_ITEMS} 条下载链接（当前 ${uris.length} 条）。` },
        null,
        true,
      );
      scheduleFocusFirstInvalidField(() => newTaskFormRef.current);
      return;
    }
    for (let i = 0; i < uris.length; i += 1) {
      const uriCheck = validateDownloadUri(uris[i]);
      if (!uriCheck.valid) {
        newTaskValidation.setFieldErrors(
          { url: uris.length > 1 ? `第 ${i + 1} 条链接格式有误：${uriCheck.message}` : uriCheck.message },
          null,
          true,
        );
        scheduleFocusFirstInvalidField(() => newTaskFormRef.current);
        return;
      }
    }
    if (torrentSnapshot.length > MAX_DOWNLOAD_BATCH_ITEMS) {
      newTaskValidation.setFormError(`单次最多支持上传 ${MAX_DOWNLOAD_BATCH_ITEMS} 个 .torrent 种子文件。`);
      return;
    }
    if (!savePath.trim()) {
      const msg = '请先选择 NAS 落盘保存目录。';
      newTaskValidation.setFieldErrors({ savePath: msg }, null, true);
      scheduleFocusFirstInvalidField(() => newTaskFormRef.current);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext(providerId);
    if (!ctx) {
      newTaskValidation.setFormError('缺少下载后端会话上下文，无法创建下载任务。');
      return;
    }
    beginMutation();
    try {
      if (uris.length === 1 && torrentSnapshot.length === 0) {
        const singleUri = uris[0];
        const safeName = inferDownloadTaskName(singleUri, tasks.length + 1);
        const res = await workbenchApiPost<LiveDownloadActionPayload>(ctx, '/api/tasks', {
          sourceUri: singleUri,
          savePath,
        });
        if (!mountedRef.current) return;
        if (!res.ok || !res.data || res.data.ok !== true) {
          if (isDownloadTransportUncertain(res)) {
            setMagnetOrUrl((prev) => removeSettledDownloadUrisFromInput(prev, [singleUri]));
            setUnconfirmedSubmitItems((prev) =>
              mergeUnconfirmedDownloadItems(prev, [
                {
                  kind: 'uri',
                  label: singleUri,
                  sourceUri: singleUri,
                  savePath,
                  existingTaskIds: [...knownTaskIds],
                },
              ]),
            );
            newTaskValidation.setFormError(null);
          } else {
            newTaskValidation.setFormError(res.error ?? '添加下载任务失败。');
          }
          return;
        }
        newTaskValidation.reset();
        setMagnetOrUrl((prev) => removeSettledDownloadUrisFromInput(prev, [singleUri]));
        const created = res.data.task;
        if (created) {
          setTasks((prev) => [created, ...prev.filter((item) => item.id !== created.id)]);
          setUnconfirmedSubmitItems((prev) =>
            recordConfirmedTaskIdsOnUnconfirmedItems(prev, [created.id]),
          );
        }
        if (existingUnconfirmedCount === 0) {
          setNewTaskModalOpen(false);
          setNotice(`已添加下载任务「${res.data.task?.name ?? safeName}」至 ${savePath}`);
        } else {
          setNotice(
            `已添加下载任务「${res.data.task?.name ?? safeName}」至 ${savePath}，另有 ${existingUnconfirmedCount} 项待核实，请刷新核实或放弃提示`,
          );
        }
        return;
      }

      let prevRetryUris = [...uris];
      let prevRetryTorrentIds = torrentSnapshot.map((item) => item.id);
      const applySettledDelta = (nextRetryUris: readonly string[], nextRetryTorrentIds: readonly string[]) => {
        const newlySettledUris = computeSettledDownloadUris(prevRetryUris, nextRetryUris);
        const nextTorrentSet = new Set(nextRetryTorrentIds);
        const newlySettledTorrentIds = new Set(
          prevRetryTorrentIds.filter((id) => !nextTorrentSet.has(id)),
        );
        prevRetryUris = [...nextRetryUris];
        prevRetryTorrentIds = [...nextRetryTorrentIds];
        if (newlySettledUris.length > 0) {
          setMagnetOrUrl((prev) => removeSettledDownloadUrisFromInput(prev, newlySettledUris));
        }
        if (newlySettledTorrentIds.size > 0) {
          setSelectedTorrents((prev) => prev.filter((item) => !newlySettledTorrentIds.has(item.id)));
        }
      };

      const result = await executeBatchDownloadSubmission({
        uris,
        torrents: torrentSnapshot,
        uriChunkSize: DOWNLOAD_URI_SUBMIT_CHUNK_SIZE,
        torrentChunkSize: DOWNLOAD_TORRENT_SUBMIT_CHUNK_SIZE,
        readTorrent: (item) => readFileAsBase64(item.file),
        sendUriBatch: (chunkUris) =>
          workbenchApiPost<DownloadBatchCreatePayloadLike>(ctx, '/api/tasks/batch', {
            sourceUris: chunkUris,
            savePath,
          }),
        sendTorrentBatch: (chunkTorrents) =>
          workbenchApiPost<DownloadBatchCreatePayloadLike>(ctx, '/api/tasks/torrent', {
            torrents: chunkTorrents,
            savePath,
          }),
        onConfirmedTasks: (chunkTasks) => {
          if (!mountedRef.current || chunkTasks.length === 0) return;
          const chunkIds = new Set(chunkTasks.map((item) => item.id));
          for (const id of chunkIds) {
            knownTaskIds.add(id);
          }
          setTasks((prev) => [...chunkTasks, ...prev.filter((item) => !chunkIds.has(item.id))]);
          setUnconfirmedSubmitItems((prev) =>
            recordConfirmedTaskIdsOnUnconfirmedItems(prev, [...chunkIds]),
          );
        },
        onRemainingState: ({ retryUris, retryTorrentIds }) => {
          if (!mountedRef.current) return;
          applySettledDelta(retryUris, retryTorrentIds);
        },
      });
      if (!mountedRef.current) return;

      applySettledDelta(result.retryUris, result.retryTorrentIds);
      const torrentNameById = new Map(torrentSnapshot.map((item) => [item.id, item.name]));
      const existingIdsForUnconfirmed = [...knownTaskIds];
      const newUnconfirmedItems: UnconfirmedDownloadSubmitItem[] = [
        ...result.unconfirmedUris.map((uri) => ({
          kind: 'uri' as const,
          label: uri,
          sourceUri: uri,
          savePath,
          existingTaskIds: existingIdsForUnconfirmed,
        })),
        ...result.unconfirmedTorrentIds.map((id) => ({
          kind: 'torrent' as const,
          label: torrentNameById.get(id) ?? id,
          savePath,
          existingTaskIds: existingIdsForUnconfirmed,
        })),
      ];
      if (newUnconfirmedItems.length > 0) {
        setUnconfirmedSubmitItems((prev) => mergeUnconfirmedDownloadItems(prev, newUnconfirmedItems));
      }
      const totalUnconfirmedCount = existingUnconfirmedCount + newUnconfirmedItems.length;

      if (result.failedCount === 0 && result.unconfirmedCount === 0) {
        newTaskValidation.reset();
        if (totalUnconfirmedCount === 0) {
          setNewTaskModalOpen(false);
          setNotice(`已成功添加 ${result.createdTasks.length} 个下载任务至 ${savePath}`);
        } else {
          setNotice(
            `已成功添加 ${result.createdTasks.length} 个下载任务至 ${savePath}，另有 ${totalUnconfirmedCount} 项待核实，请刷新核实或放弃提示`,
          );
        }
      } else {
        const firstErr = result.errorMessages[0] ?? '部分任务创建失败';
        if (result.failedCount > 0) {
          newTaskValidation.setFormError(
            result.createdTasks.length > 0
              ? `已确认添加 ${result.createdTasks.length} 个任务，另有 ${result.failedCount} 项失败：${firstErr}`
              : firstErr,
          );
        } else {
          newTaskValidation.setFormError(null);
        }
        if (result.createdTasks.length > 0 || totalUnconfirmedCount > 0) {
          const parts: string[] = [];
          if (result.createdTasks.length > 0) parts.push(`已确认添加 ${result.createdTasks.length} 个`);
          if (result.failedCount > 0) parts.push(`${result.failedCount} 项失败`);
          if (totalUnconfirmedCount > 0) parts.push(`${totalUnconfirmedCount} 项待核实`);
          setNotice(`${parts.join('，')}，请核对后决定是否重试`);
        }
      }
    } catch (err) {
      if (mountedRef.current) {
        const msg = err instanceof Error && err.message ? err.message : '提交下载任务时发生异常，请核对后重试。';
        newTaskValidation.setFormError(msg);
      }
    } finally {
      if (mountedRef.current) {
        setMutationBusy(false);
      }
    }
  };

  return {
    handleBrowseNasDirectory,
    handleCreateNasSubfolder,
    handleBulkTaskAction,
    handleSaveSchedule,
    handleStepDownloadLimit,
    handleStepUploadLimit,
    handleTogglePauseResume,
    handleConfirmDeleteTask,
    handleClearOrphanTasks,
    handleCopyTaskLink,
    handleSelectTorrentFiles,
    handleRefreshUnconfirmedItems,
    handleAddDownloadTask,
  };
}
