import React, { useCallback, useId, useRef, useState } from 'react';
import { ConfirmActionModal, useConfirmAction } from '../components/ConfirmActionModal';
import {
  getActiveElementInRoot,
  resolveNeighborItemIds,
  scheduleFocusAfterRemoval,
} from '../components/useModalKeyboardFocus';
import { FolderBrowserModal } from '../components/FolderBrowserModal';
import {
  CLOUD_SYNC_PROVIDERS,
  type CloudSyncConflictPolicy,
  type CloudSyncDirection,
  type CloudSyncProviderId,
  type CloudSyncTask,
  closeCloudLogoutModal,
  getActiveAccountTasks,
  normalizeCloudSyncExtensions,
  openCloudLogoutModal,
  parseCloudSyncRuleList,
  setCloudLogoutWipeOption,
  type WebdavSchedule,
} from '../lib/pluginWorkbenches';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../lib/useFormValidation';
import {
  formatBackendUnavailableMessage,
  resolveWorkbenchRuntimeContext,
  workbenchApiPost,
} from '../lib/workbenchClient';
import { CloudSyncAuthPanel } from './cloudsync/CloudSyncAuthPanel';
import { CloudSyncHistoryModal } from './cloudsync/CloudSyncHistoryModal';
import { CloudSyncLogoutModal } from './cloudsync/CloudSyncLogoutModal';
import { CloudSyncTaskList } from './cloudsync/CloudSyncTaskList';
import { CloudSyncTaskModal } from './cloudsync/CloudSyncTaskModal';
import {
  CLOUDSYNC_TASK_POLL_INTERVAL_MS,
  hasActiveCloudSyncTasks,
  type CloudSyncTaskFormField,
  type LiveCloudTaskActionPayload,
} from './cloudsync/types';
import { useCloudSyncState } from './cloudsync/useCloudSyncState';

export { CLOUDSYNC_TASK_POLL_INTERVAL_MS, hasActiveCloudSyncTasks };

export interface CloudSyncWorkbenchProps {
  providerId: CloudSyncProviderId;
}

export const CloudSyncWorkbench: React.FC<CloudSyncWorkbenchProps> = ({
  providerId,
}) => {
  const providerMeta = CLOUD_SYNC_PROVIDERS[providerId];
  const confirmAction = useConfirmAction();
  const containerRef = useRef<HTMLDivElement | null>(null);
  const newTaskFormRef = useRef<HTMLDivElement | null>(null);
  const newTaskErrorId = useId();
  const newTaskValidation = useFormValidation<CloudSyncTaskFormField>();
  const { reset: resetNewTaskValidation } = newTaskValidation;

  const [newTaskModalOpen, setNewTaskModalOpen] = useState<boolean>(false);
  const [editingTaskId, setEditingTaskId] = useState<string | null>(null);
  const [taskModalTriggerId, setTaskModalTriggerId] = useState<string>('cloudsync-open-new-task-btn');
  const [newTaskName, setNewTaskName] = useState<string>(`${providerMeta.providerName}增量同步`);
  const [newTaskDirection, setNewTaskDirection] = useState<CloudSyncDirection>('upload');
  const [newTaskNasPath, setNewTaskNasPath] = useState<string>('');
  const [newTaskCloudPath, setNewTaskCloudPath] = useState<string>('');
  const [newTaskSchedule, setNewTaskSchedule] = useState<WebdavSchedule>('6h');
  const [newTaskConflictPolicy, setNewTaskConflictPolicy] =
    useState<CloudSyncConflictPolicy>('conflict_copy');
  const [newTaskExcludeGlobs, setNewTaskExcludeGlobs] = useState<string>('');
  const [newTaskExcludeExtensions, setNewTaskExcludeExtensions] = useState<string>('');
  const [newTaskMaxFileSizeMb, setNewTaskMaxFileSizeMb] = useState<string>('0');
  const [newTaskUploadLimitKbps, setNewTaskUploadLimitKbps] = useState<string>('0');
  const [newTaskDownloadLimitKbps, setNewTaskDownloadLimitKbps] = useState<string>('0');
  const [folderPickerOpen, setFolderPickerOpen] = useState<boolean>(false);

  const handleDefaultNasPathResolved = useCallback((dirs: readonly string[]) => {
    setNewTaskNasPath((prev) => (prev && dirs.includes(prev) ? prev : prev || dirs[0] || ''));
  }, []);

  const handleProviderReset = useCallback(() => {
    setNewTaskName(`${providerMeta.providerName}增量同步`);
    setEditingTaskId(null);
    setTaskModalTriggerId('cloudsync-open-new-task-btn');
    setNewTaskDirection('upload');
    setNewTaskNasPath('');
    setNewTaskCloudPath('');
    setNewTaskSchedule('6h');
    resetNewTaskValidation();
    setNewTaskConflictPolicy('conflict_copy');
    setNewTaskExcludeGlobs('');
    setNewTaskExcludeExtensions('');
    setNewTaskMaxFileSizeMb('0');
    setNewTaskUploadLimitKbps('0');
    setNewTaskDownloadLimitKbps('0');
    setNewTaskModalOpen(false);
    setFolderPickerOpen(false);
  }, [providerMeta.providerName, resetNewTaskValidation]);

  const cs = useCloudSyncState({
    providerId,
    onDefaultNasPathResolved: handleDefaultNasPathResolved,
    onProviderReset: handleProviderReset,
  });

  const handleCloseNewTaskModal = () => {
    if (cs.mutationBusy || folderPickerOpen) {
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
    setNewTaskNasPath((prev) => prev || cs.nasDirectories[0] || '');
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

  const handleSaveSyncTask = async () => {
    if (cs.mutationBusy) {
      return;
    }
    newTaskValidation.setFieldErrors({}, null, false);
    if (!cs.state.activeAccount) {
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
      expectedAccountId: cs.state.activeAccount.accountId,
      expectedSessionEpoch: cs.sessionEpoch,
    };
    cs.setMutationBusy(true);
    try {
      const endpoint = editingTaskId ? '/api/tasks/update' : '/api/tasks';
      const payload = editingTaskId ? { ...commonPayload, taskId: editingTaskId } : commonPayload;
      const res = await workbenchApiPost<LiveCloudTaskActionPayload>(ctx, endpoint, payload);
      if (!cs.mountedRef.current) return;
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
      await cs.fetchLiveTasks({ advanceStatusSeq: true });
      cs.toast(wasEditing ? `已更新同步任务「${savedName}」` : `已创建同步任务「${savedName}」`);
    } finally {
      if (cs.mountedRef.current) {
        cs.setMutationBusy(false);
      }
    }
  };

  const handleTaskAction = async (
    taskId: string,
    action: 'pause' | 'resume' | 'run_now' | 'delete',
  ): Promise<string | null> => {
    if (!cs.state.activeAccount || cs.mutationBusy) {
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
            ...resolveNeighborItemIds(getActiveAccountTasks(cs.state), taskId).map(
              (id) => `cloudsync-task-delete-${id}`,
            ),
            'cloudsync-open-new-task-btn',
          ]
        : [];
    cs.setMutationBusy(true);
    cs.setActionError(null);
    try {
      const res = await workbenchApiPost<LiveCloudTaskActionPayload>(ctx, '/api/tasks/action', {
        taskId,
        action,
        expectedAccountId: cs.state.activeAccount.accountId,
        expectedSessionEpoch: cs.sessionEpoch,
      });
      if (!cs.mountedRef.current) return null;
      if (!res.ok || !res.data || res.data.ok !== true) {
        const errMsg = res.error ?? '更新同步任务失败。';
        cs.setActionError(errMsg);
        return errMsg;
      }
      await cs.fetchLiveTasks({ advanceStatusSeq: true });
      const labelMap: Record<typeof action, string> = {
        pause: '已暂停同步任务',
        resume: '已恢复同步任务',
        run_now: '已触发立即同步',
        delete: '已删除同步任务',
      };
      cs.toast(labelMap[action]);
      if (action === 'delete' && cs.mountedRef.current) {
        scheduleFocusAfterRemoval(containerRef.current, candidateIds, originEl);
      }
      return null;
    } finally {
      if (cs.mountedRef.current) {
        cs.setMutationBusy(false);
      }
    }
  };

  const handleRequestDeleteTask = (task: CloudSyncTask) => {
    confirmAction.requestConfirm({
      modalId: `cloudsync-confirm-delete-task-modal-${providerId}`,
      title: '删除同步任务',
      subtitle: `${task.name} · ${task.nasPath}`,
      warning:
        '删除后将移除该云盘同步任务配置并停止后续定时调度；小米 NAS 存储池与云端网盘中已存在的文件会完整保留，不会被删除。',
      confirmLabel: '确认删除任务',
      busyLabel: '正在删除任务…',
      triggerElementId: `cloudsync-task-delete-${task.id}`,
      onConfirm: () => handleTaskAction(task.id, 'delete'),
    });
  };

  return (
    <div ref={containerRef} className="hg-workbench-stack" data-testid={`cloudsync-workbench-${providerId}`}>
      {cs.actionError ? (
        <div className="hg-modal-danger-box" role="alert" data-testid="cloudsync-action-error">
          {cs.actionError}
        </div>
      ) : null}

      <CloudSyncAuthPanel
        providerId={providerId}
        state={cs.state}
        guideExpanded={cs.guideExpanded}
        hadPreviousConnection={cs.hadPreviousConnection}
        qrUrl={cs.qrUrl}
        liveQrMatrix={cs.liveQrMatrix}
        cleanupIncomplete={cs.cleanupIncomplete}
        liveLoaded={cs.liveLoaded}
        poolReady={cs.poolReady}
        loadingStatus={cs.loadingStatus}
        mutationBusy={cs.mutationBusy}
        onRefreshStatus={() => void cs.fetchLiveStatus()}
        onToggleGuide={() => cs.setGuideExpanded((v) => !v)}
        onAppIdInputChange={(nextValue) =>
          cs.setState((prev) => ({
            ...prev,
            appIdInput: nextValue,
            appIdVerifyError: null,
          }))
        }
        onVerifyAndContinue={() => void cs.handleVerifyAndContinue()}
        onCancelChangeAppId={() =>
          cs.setState((prev) => ({
            ...prev,
            phase: 'connected',
            appIdInput: prev.savedAppId,
            appIdVerifyError: null,
          }))
        }
        onOpenChangeAppId={cs.handleOpenChangeAppId}
        onRefreshQrExpired={() => {
          const ctx = resolveWorkbenchRuntimeContext(providerId);
          if (!ctx) {
            cs.setActionError(formatBackendUnavailableMessage(`刷新${providerMeta.providerName}扫码授权码`));
            return;
          }
          void cs.handleStartLiveQrSession(ctx);
        }}
        onPollQrSession={() => void cs.handlePollQrSession()}
        onRefreshQrLive={() => {
          const ctx = resolveWorkbenchRuntimeContext(providerId);
          if (!ctx) {
            cs.setActionError(`当前尚未连接后端会话，无法刷新${providerMeta.providerName}扫码授权码。`);
            return;
          }
          void cs.handleStartLiveQrSession(ctx);
        }}
        onOpenLogoutModal={() => {
          cs.setLogoutActionError(null);
          cs.setState((prev) => openCloudLogoutModal(prev));
        }}
        onOpenCreateTaskModal={handleOpenCreateTaskModal}
        onExceptionPrimaryAction={(action) => void cs.handleExceptionPrimaryAction(action)}
      />

      <CloudSyncTaskList
        providerId={providerId}
        state={cs.state}
        activeTasks={cs.activeTasks}
        mutationBusy={cs.mutationBusy}
        onTaskAction={(taskId, action) => void handleTaskAction(taskId, action)}
        onOpenEditTaskModal={handleOpenEditTaskModal}
        onOpenHistoryModal={cs.handleOpenHistoryModal}
        onRequestDeleteTask={handleRequestDeleteTask}
      />

      <CloudSyncLogoutModal
        providerId={providerId}
        state={cs.state}
        logoutActionError={cs.logoutActionError}
        onClose={() => {
          cs.setLogoutActionError(null);
          cs.setState((prev) => closeCloudLogoutModal(prev));
        }}
        onToggleWipeLocalData={(checked) =>
          cs.setState((prev) => setCloudLogoutWipeOption(prev, checked))
        }
        onConfirmLogout={() => void cs.handleConfirmLogout()}
        onRecoveryAction={(actionType) => void cs.handleLogoutRecoveryAction(actionType)}
      />

      <CloudSyncTaskModal
        providerId={providerId}
        isOpen={newTaskModalOpen}
        editingTaskId={editingTaskId}
        folderPickerOpen={folderPickerOpen}
        mutationBusy={cs.mutationBusy}
        triggerElementId={taskModalTriggerId}
        formRef={newTaskFormRef}
        errorId={newTaskErrorId}
        validation={newTaskValidation}
        name={newTaskName}
        direction={newTaskDirection}
        conflictPolicy={newTaskConflictPolicy}
        nasPath={newTaskNasPath}
        cloudPath={newTaskCloudPath}
        schedule={newTaskSchedule}
        excludeGlobs={newTaskExcludeGlobs}
        excludeExtensions={newTaskExcludeExtensions}
        maxFileSizeMb={newTaskMaxFileSizeMb}
        uploadLimitKbps={newTaskUploadLimitKbps}
        downloadLimitKbps={newTaskDownloadLimitKbps}
        onNameChange={(val) => {
          setNewTaskName(val);
          newTaskValidation.clearFieldError('name');
        }}
        onDirectionChange={(val) => {
          setNewTaskDirection(val);
          newTaskValidation.setFormError(null);
        }}
        onConflictPolicyChange={(val) => {
          setNewTaskConflictPolicy(val);
          newTaskValidation.setFormError(null);
        }}
        onOpenFolderPicker={() => setFolderPickerOpen(true)}
        onCloudPathChange={(val) => {
          setNewTaskCloudPath(val);
          newTaskValidation.clearFieldError('cloudPath');
        }}
        onScheduleChange={(val) => {
          setNewTaskSchedule(val);
          newTaskValidation.setFormError(null);
        }}
        onExcludeGlobsChange={(val) => {
          setNewTaskExcludeGlobs(val);
          newTaskValidation.setFormError(null);
        }}
        onExcludeExtensionsChange={(val) => {
          setNewTaskExcludeExtensions(val);
          newTaskValidation.setFormError(null);
        }}
        onMaxFileSizeMbChange={(val) => {
          setNewTaskMaxFileSizeMb(val);
          newTaskValidation.clearFieldError('maxFileSize');
        }}
        onUploadLimitKbpsChange={(val) => {
          setNewTaskUploadLimitKbps(val);
          newTaskValidation.clearFieldError('uploadLimit');
        }}
        onDownloadLimitKbpsChange={(val) => {
          setNewTaskDownloadLimitKbps(val);
          newTaskValidation.clearFieldError('downloadLimit');
        }}
        onClose={handleCloseNewTaskModal}
        onSave={() => void handleSaveSyncTask()}
      />

      <CloudSyncHistoryModal
        providerId={providerId}
        task={cs.historyModalTask}
        triggerElementId={cs.historyModalTriggerId}
        entries={cs.historyEntries}
        page={cs.historyPage}
        total={cs.historyTotal}
        totalPages={cs.historyTotalPages}
        loading={cs.historyLoading}
        error={cs.historyError}
        onClose={cs.handleCloseHistoryModal}
        onPageChange={(taskId, nextPage) => void cs.fetchTaskHistory(taskId, nextPage)}
      />

      {folderPickerOpen ? (
        <FolderBrowserModal
          modalId="cloudsync-folder-modal-nas"
          title="选择 NAS 同步目录"
          storageLabel="小米 NAS 本地存储池"
          directories={cs.nasDirectories}
          initialPath={newTaskNasPath}
          triggerElementId="cloudsync-choose-nas-btn"
          loadingDirectories={cs.loadingDirectories}
          loadError={cs.dirLoadError}
          onBrowseDirectory={cs.handleBrowseNasDirectory}
          onCreateSubfolder={cs.handleCreateNasSubfolder}
          onCancel={() => {
            cs.invalidatePendingDirBrowse();
            setFolderPickerOpen(false);
          }}
          onConfirm={(selected) => {
            cs.invalidatePendingDirBrowse();
            setNewTaskNasPath(selected);
            newTaskValidation.clearFieldError('nasPath');
            setFolderPickerOpen(false);
          }}
        />
      ) : null}

      <ConfirmActionModal {...confirmAction.modalProps} />
    </div>
  );
};
