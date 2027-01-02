import React, { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { ConfirmActionModal, useConfirmAction } from '../../../frontend/src/components/ConfirmActionModal';
import {
  getActiveElementInRoot,
  resolveNeighborItemIds,
  scheduleFocusAfterRemoval,
} from '../../../frontend/src/components/useModalKeyboardFocus';
import { useToast } from '../../../frontend/src/components/NotificationCenterProvider';
import {
  SegmentedControl,
  SegmentedTabPanel,
} from '../../../frontend/src/components/SegmentedControl';
import {
  formatBackendUnavailableMessage,
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../../frontend/src/lib/workbenchClient';
import { useVisibilityPolling } from '../../../frontend/src/lib/visibilityPolling';
import { validateHttpUrl } from '../../../frontend/src/utils/formValidators';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../../../frontend/src/lib/useFormValidation';
import type { AdaptivePickerOption } from '../../../frontend/src/lib/pickerState';
import { EMPTY_NAS_DIRECTORIES, mergeDirectoryOptions } from '../../../frontend/src/lib/folderBrowserState';
import { WebdavSharePanel } from './WebdavSharePanel';
import { WebdavRemotePanel } from './WebdavRemotePanel';
import { WebdavTransferSection } from './WebdavTransferSection';
import { WebdavConnectionModal, type ConnFieldKey } from './WebdavConnectionModal';
import { WebdavTaskModal, type TaskFieldKey } from './WebdavTaskModal';
import {
  canSaveWebdavTask,
  computeWebdavRouteSummary,
  createInitialWebdavTaskForm,
  formatWebdavConnectionMeta,
  PROVIDERS,
  readConnection,
  resolveWebdavEditPasswordPolicy,
  sameDirectoryEndpoint,
  usesDav,
  type RawBackendWebdavConnection,
  type SavedWebdavTask,
  type WebdavConnection,
  type WebdavProvider,
  type WebdavTaskFormState,
} from './webdavModels';

export { formatWebdavConnectionMeta } from './webdavModels';

export const WebdavWorkbench: React.FC = () => {
  const confirmAction = useConfirmAction();
  const [availableConnections, setAvailableConnections] = useState<WebdavConnection[]>([]);
  const [page, setPage] = useState('transfer');
  const [connProvider, setConnProvider] = useState<WebdavProvider>('webdav');
  const [credential, setCredential] = useState('');
  const [remoteKind, setRemoteKind] = useState<'directory' | 'file'>('directory');
  const [downloadPickerOpen, setDownloadPickerOpen] = useState(false);
  const dav = usesDav(connProvider);
  const oauth = !dav && connProvider !== 'pikpak';
  const [settingsLoaded, setSettingsLoaded] = useState<boolean>(false);
  const [poolReady, setPoolReady] = useState<boolean>(false);
  const [nasDirectories, setNasDirectories] = useState<readonly string[]>(EMPTY_NAS_DIRECTORIES);
  const [remoteDirectories, setRemoteDirectories] = useState<readonly string[]>(EMPTY_NAS_DIRECTORIES);
  const [loadingDirectories, setLoadingDirectories] = useState<boolean>(false);
  const [dirLoadError, setDirLoadError] = useState<string | null>(null);
  const dirBrowseSeqRef = useRef(0);
  const remoteConnection = useRef<WebdavConnection | null>(null);
  const statusRequest = useRef(0);
  const mountedRef = useRef(true);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const statusControllerRef = useRef<AbortController | null>(null);
  const tasksControllerRef = useRef<AbortController | null>(null);
  const [loadingStatus, setLoadingStatus] = useState<boolean>(
    () => typeof window !== 'undefined' && resolveWorkbenchRuntimeContext('webdav') !== null,
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      statusControllerRef.current?.abort();
      statusControllerRef.current = null;
      tasksControllerRef.current?.abort();
      tasksControllerRef.current = null;
    };
  }, []);

  const [mutationBusy, setMutationBusy] = useState<boolean>(false);
  const [taskModalOpen, setTaskModalOpen] = useState(false);
  const taskFormRef = useRef<HTMLDivElement | null>(null);
  const taskErrorId = useId();
  const taskValidation = useFormValidation<TaskFieldKey>();
  const [connModalOpen, setConnModalOpen] = useState(false);
  const [editingConn, setEditingConn] = useState<WebdavConnection | null>(null);
  const connFormRef = useRef<HTMLDivElement | null>(null);
  const connErrorId = useId();
  const connValidation = useFormValidation<ConnFieldKey>();
  const [connNameInput, setConnNameInput] = useState('');
  const [connUrlInput, setConnUrlInput] = useState('');
  const [connUserInput, setConnUserInput] = useState('');
  const [connPassInput, setConnPassInput] = useState('');
  const [folderPickerTarget, setFolderPickerTarget] = useState<'nas' | 'remote' | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const toast = useToast();
  const [formState, setFormState] = useState<WebdavTaskFormState>(() =>
    createInitialWebdavTaskForm([]),
  );
  const [savedTasks, setSavedTasks] = useState<SavedWebdavTask[]>([]);

  const fetchLiveStatus = useCallback(
    async (opts?: { signal?: AbortSignal; tasksOnly?: boolean; advanceSeq?: boolean; silent?: boolean }) => {
      if (typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('webdav');
      if (!ctx) {
        return false;
      }
      const tasksOnly = Boolean(opts?.tasksOnly);
      const advanceSeq = !tasksOnly || Boolean(opts?.advanceSeq);
      const silent = opts?.silent ?? (tasksOnly && !opts?.advanceSeq);
      // A background task read must never supersede a manual refresh or a mutation readback.
      if (advanceSeq) {
        statusRequest.current += 1;
        statusControllerRef.current?.abort();
        statusControllerRef.current = null;
        if (tasksOnly && mountedRef.current) {
          setLoadingStatus(false);
        }
      }
      const controller = new AbortController();
      if (tasksOnly) {
        tasksControllerRef.current?.abort();
        tasksControllerRef.current = controller;
      } else {
        tasksControllerRef.current?.abort();
        tasksControllerRef.current = null;
        statusControllerRef.current = controller;
        setLoadingStatus(true);
      }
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
      const request = statusRequest.current;
      try {
        const res = await workbenchApiGet<{
          ok?: boolean;
          poolReady?: boolean;
          connections?: RawBackendWebdavConnection[];
          tasks?: SavedWebdavTask[];
          nasDirectories?: string[];
        }>(ctx, tasksOnly ? '/api/tasks' : '/api/status', { signal: controller.signal });
        if (controller.signal.aborted || request !== statusRequest.current || !mountedRef.current) {
          return false;
        }
        if (!res.ok || !res.data || res.data.ok !== true) {
          if (!silent) {
            setActionError(res.error || (tasksOnly ? '读取 WebDAV 任务状态失败' : '读取 WebDAV 服务端状态失败'));
          }
          return false;
        }
        setSavedTasks(Array.isArray(res.data.tasks) ? res.data.tasks : []);
        if (tasksOnly) {
          if (!silent) {
            setActionError(null);
          }
          return true;
        }
        setSettingsLoaded(true);
        setPoolReady(Boolean(res.data.poolReady));
        const mappedConns: WebdavConnection[] = Array.isArray(res.data.connections)
          ? res.data.connections.map(readConnection)
          : [];
        setAvailableConnections(mappedConns);
        const nextNasDirs = Array.isArray(res.data.nasDirectories) ? res.data.nasDirectories : [];
        setNasDirectories(nextNasDirs);
        setFormState((prev) => {
          const validConn = mappedConns.some((c) => c.id === prev.connectionId)
            ? prev.connectionId
            : (mappedConns[0]?.id ?? '');
          const connChanged = validConn !== prev.connectionId;
          const firstConn = mappedConns.find((c) => c.id === validConn);
          return {
            ...prev,
            connectionId: validConn,
            nasPath: prev.nasPath.trim() ? prev.nasPath : (nextNasDirs[0] ?? ''),
            remotePath: connChanged ? '' : prev.remotePath,
            remotePlaceholder: firstConn ? `请选择${firstConn.name}中的目录` : '请选择远程目录',
          };
        });
        setActionError(null);
        return true;
      } finally {
        opts?.signal?.removeEventListener('abort', onExternalAbort);
        if (tasksOnly) {
          if (tasksControllerRef.current === controller) {
            tasksControllerRef.current = null;
          }
        } else if (statusControllerRef.current === controller) {
          statusControllerRef.current = null;
        }
        if (!tasksOnly && request === statusRequest.current && mountedRef.current) {
          setLoadingStatus(false);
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

  const hasRunningTask = savedTasks.some((task) => task.status === 'running');
  const pollWebdavTasks = useCallback(
    async (signal: AbortSignal) => {
      await fetchLiveStatus({ signal, tasksOnly: true });
    },
    [fetchLiveStatus],
  );

  useVisibilityPolling({
    enabled: hasRunningTask && !loadingStatus && !mutationBusy,
    intervalMs: 2500,
    poll: pollWebdavTasks,
  });

  const handleOpenCreateConnModal = () => {
    setConnProvider('webdav');
    setCredential('');
    setEditingConn(null);
    connValidation.reset();
    setConnNameInput('');
    setConnUrlInput('');
    setConnUserInput('');
    setConnPassInput('');
    setConnModalOpen(true);
  };

  const handleOpenEditConnModal = (conn: WebdavConnection) => {
    setConnProvider(conn.provider ?? 'webdav');
    setCredential('');
    setEditingConn(conn);
    connValidation.reset();
    setConnNameInput(conn.name);
    setConnUrlInput(conn.url);
    setConnUserInput(conn.username);
    setConnPassInput('');
    setConnModalOpen(true);
  };

  const handleCloseConnModal = () => {
    if (mutationBusy) {
      return;
    }
    setConnModalOpen(false);
    setEditingConn(null);
    connValidation.reset();
  };

  const editPasswordPolicy = useMemo(
    () =>
      resolveWebdavEditPasswordPolicy(editingConn, {
        url: connUrlInput,
        username: connUserInput,
      }),
    [connUrlInput, connUserInput, editingConn],
  );

  const connectionPickerOptions = useMemo<AdaptivePickerOption<string>[]>(
    () =>
      availableConnections.length > 0
        ? availableConnections.map((conn) => ({
            value: conn.id,
            label: conn.name,
            description: conn.url || PROVIDERS[conn.provider ?? 'webdav'],
          }))
        : [
            {
              value: '',
              label: '暂无远程 WebDAV 连接',
              description: '请先添加远程 WebDAV 连接节点',
            },
          ],
    [availableConnections],
  );

  const activeConnection = useMemo(
    () =>
      availableConnections.find((c) => c.id === formState.connectionId) ??
      availableConnections[0] ??
      null,
    [availableConnections, formState.connectionId],
  );

  useLayoutEffect(() => {
    const previous = remoteConnection.current;
    remoteConnection.current = activeConnection;
    if (sameDirectoryEndpoint(previous, activeConnection)) {
      return;
    }
    setRemoteKind('directory');
    if (activeConnection && !usesDav(activeConnection.provider)) {
      setFormState((prev) => ({ ...prev, direction: 'download' }));
    }
    if (previous) {
      setFormState((prev) => (prev.remotePath ? { ...prev, remotePath: '' } : prev));
    }
    dirBrowseSeqRef.current += 1;
    setRemoteDirectories(EMPTY_NAS_DIRECTORIES);
    setDirLoadError(null);
    setLoadingDirectories(false);
  }, [activeConnection]);

  const routeSummary = useMemo(
    () => computeWebdavRouteSummary(formState, availableConnections),
    [availableConnections, formState],
  );

  const canSave = useMemo(() => canSaveWebdavTask(formState), [formState]);

  const handleCloseParentTaskModal = () => {
    if (mutationBusy || folderPickerTarget !== null || downloadPickerOpen) {
      return;
    }
    taskValidation.reset();
    setTaskModalOpen(false);
  };

  const handleSaveTask = async (runNow = false) => {
    if (mutationBusy) {
      return;
    }
    taskValidation.setFieldErrors({}, null, false);
    if (!formState.name.trim()) {
      taskValidation.setFieldErrors({ name: '请填写传输任务名称。' }, null, true);
      scheduleFocusFirstInvalidField(() => taskFormRef.current);
      return;
    }
    if (!formState.connectionId) {
      taskValidation.setFieldErrors({ connection: '请先选择远程连接节点。' }, null, true);
      scheduleFocusFirstInvalidField(() => taskFormRef.current);
      return;
    }
    if (!formState.nasPath.trim()) {
      taskValidation.setFieldErrors({ nasPath: '请先选择 NAS 目录。' }, null, true);
      scheduleFocusFirstInvalidField(() => taskFormRef.current);
      return;
    }
    if (!formState.remotePath.trim() || !canSave) {
      taskValidation.setFieldErrors({ remotePath: '请先填写或选择远程路径。' }, null, true);
      scheduleFocusFirstInvalidField(() => taskFormRef.current);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      taskValidation.setFormError(
        formatBackendUnavailableMessage(`保存 WebDAV 同步任务「${formState.name.trim()}」`),
      );
      return;
    }
    setMutationBusy(true);
    setActionError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; task?: SavedWebdavTask }>(
        ctx,
        '/api/tasks',
        {
          name: formState.name.trim(),
          direction: formState.direction,
          connectionId: formState.connectionId,
          nasPath: formState.nasPath,
          remotePath: formState.remotePath,
          schedule: formState.schedule,
          remoteKind: formState.direction === 'download' ? remoteKind : 'directory',
        },
      );
      if (!res.ok || !res.data?.task) {
        taskValidation.setFormError(res.error || '保存 WebDAV 同步任务失败');
        return;
      }
      taskValidation.reset();
      setTaskModalOpen(false);
      if (runNow) {
        const run = await workbenchApiPost(ctx, '/api/tasks/action', {
          taskId: res.data.task.id,
          action: 'run_now',
        });
        await fetchLiveStatus();
        if (run.ok) {
          toast('下载已开始，可在任务列表查看结果。');
        } else {
          setActionError(`任务已保存，启动失败：${run.error || '请重试'}`);
        }
      } else {
        await fetchLiveStatus();
        toast(`已保存传输任务：${res.data.task.name}`);
      }
    } finally {
      setMutationBusy(false);
    }
  };

  const handleSaveConnection = async () => {
    const trimmedName = connNameInput.trim();
    const trimmedUrl = connUrlInput.trim();
    const trimmedUser = connUserInput.trim();
    connValidation.setFieldErrors({}, null, false);
    if (!trimmedName) {
      connValidation.setFieldErrors({ name: '请填写远程连接名称。' }, null, true);
      scheduleFocusFirstInvalidField(() => connFormRef.current);
      return;
    }
    if (dav) {
      const urlCheck = validateHttpUrl(trimmedUrl);
      if (!urlCheck.valid) {
        connValidation.setFieldErrors({ url: urlCheck.message }, null, true);
        scheduleFocusFirstInvalidField(() => connFormRef.current);
        return;
      }
    }
    if (!editingConn && oauth && !credential.trim()) {
      connValidation.setFieldErrors({ credential: '请粘贴 rclone 授权配置。' }, null, true);
      scheduleFocusFirstInvalidField(() => connFormRef.current);
      return;
    }
    if (connProvider === 'pikpak' && !trimmedUser) {
      connValidation.setFieldErrors({ user: '请填写 PikPak 账号。' }, null, true);
      scheduleFocusFirstInvalidField(() => connFormRef.current);
      return;
    }
    if (connProvider === 'pikpak' && !editingConn && !connPassInput) {
      connValidation.setFieldErrors({ pass: '请填写 PikPak 登录密码。' }, null, true);
      scheduleFocusFirstInvalidField(() => connFormRef.current);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      connValidation.setFormError(
        formatBackendUnavailableMessage(editingConn ? '编辑远程 WebDAV 连接' : '添加远程 WebDAV 连接'),
      );
      return;
    }
    setMutationBusy(true);
    connValidation.setFormError(null);
    setActionError(null);
    try {
      const payload = {
        ...(editingConn ? { id: editingConn.id } : {}),
        name: trimmedName,
        url: trimmedUrl,
        username: trimmedUser,
        provider: connProvider,
        ...(oauth ? { credential } : { password: connPassInput }),
      };
      const res = await workbenchApiPost<{ ok?: boolean; connection?: RawBackendWebdavConnection }>(
        ctx,
        '/api/connections',
        payload,
      );
      if (!res.ok || !res.data?.connection) {
        connValidation.setFormError(res.error || '保存远程 WebDAV 连接失败');
        if (res.errorCode === 'CONNECTION_NOT_FOUND') {
          await fetchLiveStatus();
        }
        return;
      }
      const saved = readConnection(res.data.connection);
      setAvailableConnections((prev) =>
        prev.some((conn) => conn.id === saved.id)
          ? prev.map((conn) => (conn.id === saved.id ? saved : conn))
          : [...prev, saved],
      );
      const savedNotice = editingConn
        ? `已更新远程 WebDAV 连接：${saved.name}（已保留关联任务）`
        : `已添加远程 WebDAV 连接：${saved.name}`;
      setConnNameInput('');
      setConnUrlInput('');
      setConnUserInput('');
      setConnPassInput('');
      setCredential('');
      setEditingConn(null);
      connValidation.reset();
      setConnModalOpen(false);
      const refreshed = await fetchLiveStatus();
      toast(savedNotice);
      if (!refreshed) {
        setActionError('未能读取最新状态，请刷新重试。');
      }
    } finally {
      setMutationBusy(false);
    }
  };

  const handleDeleteConnection = async (connectionId: string, name: string): Promise<string | null> => {
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      return formatBackendUnavailableMessage(`删除远程连接 ${name}`);
    }
    const originEl = getActiveElementInRoot(containerRef.current);
    const candidateIds = [
      ...resolveNeighborItemIds(availableConnections, connectionId).map(
        (id) => `webdav-delete-conn-${id}`,
      ),
      'webdav-open-conn-modal-btn',
    ];
    setMutationBusy(true);
    setActionError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/connections/delete', {
        id: connectionId,
      });
      if (!res.ok) {
        const errMsg = res.error || '删除远程 WebDAV 连接失败';
        setActionError(errMsg);
        return errMsg;
      }
      await fetchLiveStatus();
      toast(`已删除远程 WebDAV 连接：${name}`);
      scheduleFocusAfterRemoval(containerRef.current, candidateIds, originEl);
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  const handleTaskAction = async (
    taskId: string,
    action: 'run_now' | 'delete',
    taskName: string,
  ): Promise<string | null> => {
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      return formatBackendUnavailableMessage(`操作 WebDAV 任务 ${taskName}`);
    }
    const originEl = action === 'delete' ? getActiveElementInRoot(containerRef.current) : null;
    const candidateIds =
      action === 'delete'
        ? [
            ...resolveNeighborItemIds(savedTasks, taskId).map((id) => `webdav-delete-task-${id}`),
            'webdav-open-task-modal-btn',
          ]
        : [];
    setMutationBusy(true);
    setActionError(null);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/tasks/action', {
        taskId,
        action,
      });
      if (!res.ok) {
        const errMsg = res.error || '操作 WebDAV 任务失败';
        setActionError(errMsg);
        return errMsg;
      }
      await fetchLiveStatus({ tasksOnly: true, advanceSeq: true });
      toast(
        action === 'run_now' ? `已触发后台同步任务：${taskName}` : `已删除 WebDAV 任务：${taskName}`,
      );
      if (action === 'delete') {
        scheduleFocusAfterRemoval(containerRef.current, candidateIds, originEl);
      }
      return null;
    } finally {
      setMutationBusy(false);
    }
  };

  const handleBrowseDirectories = async (target: 'nas' | 'remote', parentPath?: string) => {
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      return;
    }
    const targetConnId = activeConnection?.id ?? '';
    if (target === 'remote' && !targetConnId) {
      return;
    }
    const reqSeq = ++dirBrowseSeqRef.current;
    setLoadingDirectories(true);
    setDirLoadError(null);
    try {
      const qs =
        target === 'remote'
          ? `?target=remote&connectionId=${encodeURIComponent(targetConnId)}&parent=${encodeURIComponent(parentPath || '/')}`
          : `?target=nas&parent=${encodeURIComponent(parentPath || '')}`;
      const res = await workbenchApiGet<{ ok?: boolean; directories?: string[] }>(
        ctx,
        `/api/directories${qs}`,
      );
      if (reqSeq !== dirBrowseSeqRef.current) {
        return;
      }
      if (!res.ok || !res.data) {
        setDirLoadError(res.error || '读取目录列表失败');
        return;
      }
      const list = Array.isArray(res.data.directories) ? res.data.directories : [];
      if (target === 'remote') {
        setRemoteDirectories((prev) => mergeDirectoryOptions(prev, list));
      } else {
        setNasDirectories((prev) => mergeDirectoryOptions(prev, list));
      }
    } finally {
      if (reqSeq === dirBrowseSeqRef.current) {
        setLoadingDirectories(false);
      }
    }
  };

  const handleCreateSubfolder = async (parentPath: string, name: string) => {
    const target = folderPickerTarget ?? 'nas';
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      return { ok: false, error: '当前未连接到 WebDAV 服务端接口' };
    }
    const targetConnId = activeConnection?.id ?? '';
    const payload =
      target === 'remote'
        ? { target: 'remote', connectionId: targetConnId, parentPath, name }
        : { target: 'nas', parentPath, name };
    const res = await workbenchApiPost<{ ok?: boolean; path?: string; directories?: string[] }>(
      ctx,
      '/api/directories/mkdir',
      payload,
    );
    if (target === 'remote' && !sameDirectoryEndpoint(activeConnection, remoteConnection.current)) {
      return { ok: false, error: '远程连接已切换，请查看当前连接的目录。' };
    }
    if (!res.ok || !res.data?.path) {
      return { ok: false, error: res.error || '新建子目录失败' };
    }
    const createdPath = res.data.path;
    const dirs = Array.isArray(res.data.directories) ? res.data.directories : [];
    if (target === 'nas') {
      const merged = mergeDirectoryOptions(nasDirectories, dirs, { preservePaths: [createdPath] });
      setNasDirectories((prev) =>
        mergeDirectoryOptions(prev, dirs, { preservePaths: [createdPath] }),
      );
      return { ok: true, path: createdPath, directories: merged };
    }
    const mergedRemote = mergeDirectoryOptions(remoteDirectories, dirs, {
      preservePaths: [createdPath],
    });
    setRemoteDirectories((prev) =>
      mergeDirectoryOptions(prev, dirs, { preservePaths: [createdPath] }),
    );
    return { ok: true, path: createdPath, directories: mergedRemote };
  };

  const handleRequestDeleteConnection = (conn: WebdavConnection) => {
    const meta = formatWebdavConnectionMeta(conn);
    confirmAction.requestConfirm({
      modalId: 'webdav-confirm-delete-conn-modal',
      title: '删除远程连接',
      subtitle: [conn.name, meta.url].filter(Boolean).join(' · '),
      warning:
        '删除后将立即移除该远程连接的地址与已保存凭据；若仍有传输任务引用此连接，须先清理关联任务后才能删除。已经写入小米 NAS 存储池的历史文件会完整保留，不会被删除。',
      confirmLabel: '确认删除连接',
      busyLabel: '正在删除连接…',
      triggerElementId: `webdav-delete-conn-${conn.id}`,
      onConfirm: () => handleDeleteConnection(conn.id, conn.name),
    });
  };

  const handleRequestDeleteTask = (task: SavedWebdavTask) => {
    confirmAction.requestConfirm({
      modalId: 'webdav-confirm-delete-task-modal',
      title: '删除传输任务',
      subtitle: `${task.name} · ${task.routeSummaryText}`,
      warning:
        '删除后将移除该 WebDAV 传输任务及其定时计划；远程连接配置和小米 NAS 存储池中已写入的文件会完整保留，不会被删除。',
      confirmLabel: '确认删除任务',
      busyLabel: '正在删除任务…',
      triggerElementId: `webdav-delete-task-${task.id}`,
      onConfirm: () => handleTaskAction(task.id, 'delete', task.name),
    });
  };

  return (
    <div ref={containerRef} className="hg-workbench-stack" data-testid="webdav-workbench">
      <SegmentedControl
        role="tablist"
        idPrefix="webdav-workbench"
        ariaLabel="WebDAV 工作台"
        value={page}
        onChange={(nextPage) => {
          setActionError(null);
          setPage(nextPage);
        }}
        options={[
          { id: 'transfer', label: '文件传输' },
          { id: 'share', label: '局域网共享' },
          { id: 'remote', label: '远程访问' },
        ]}
      />
      <SegmentedTabPanel idPrefix="webdav-workbench" optionId="share" hidden={page !== 'share'}>
        {page === 'share' ? <WebdavSharePanel /> : null}
      </SegmentedTabPanel>
      <SegmentedTabPanel idPrefix="webdav-workbench" optionId="remote" hidden={page !== 'remote'}>
        {page === 'remote' ? <WebdavRemotePanel /> : null}
      </SegmentedTabPanel>
      <SegmentedTabPanel
        idPrefix="webdav-workbench"
        optionId="transfer"
        className="hg-workbench-stack"
        hidden={page !== 'transfer'}
      >
        {page === 'transfer' ? (
          <WebdavTransferSection
            actionError={actionError}
            loadingStatus={loadingStatus}
            mutationBusy={mutationBusy}
            settingsLoaded={settingsLoaded}
            poolReady={poolReady}
            availableConnections={availableConnections}
            savedTasks={savedTasks}
            onRefresh={() => void fetchLiveStatus()}
            onOpenCreateConnModal={handleOpenCreateConnModal}
            onOpenTaskModal={() => {
              taskValidation.reset();
              setTaskModalOpen(true);
            }}
            onOpenEditConnModal={handleOpenEditConnModal}
            onRequestDeleteConnection={handleRequestDeleteConnection}
            onRunTaskNow={(task) => void handleTaskAction(task.id, 'run_now', task.name)}
            onRequestDeleteTask={handleRequestDeleteTask}
          />
        ) : null}
      </SegmentedTabPanel>

      <WebdavTaskModal
        isOpen={taskModalOpen}
        mutationBusy={mutationBusy}
        loadingStatus={loadingStatus}
        settingsLoaded={settingsLoaded}
        availableConnections={availableConnections}
        connectionPickerOptions={connectionPickerOptions}
        activeConnection={activeConnection}
        formState={formState}
        setFormState={setFormState}
        remoteKind={remoteKind}
        setRemoteKind={setRemoteKind}
        routeSummary={routeSummary}
        folderPickerTarget={folderPickerTarget}
        setFolderPickerTarget={setFolderPickerTarget}
        downloadPickerOpen={downloadPickerOpen}
        setDownloadPickerOpen={setDownloadPickerOpen}
        nasDirectories={nasDirectories}
        remoteDirectories={remoteDirectories}
        loadingDirectories={loadingDirectories}
        dirLoadError={dirLoadError}
        taskFormRef={taskFormRef}
        taskErrorId={taskErrorId}
        taskValidation={taskValidation}
        onClose={handleCloseParentTaskModal}
        onSaveTask={(runNow) => void handleSaveTask(runNow)}
        onBrowseDirectories={(target, parentPath) => void handleBrowseDirectories(target, parentPath)}
        onCreateSubfolder={handleCreateSubfolder}
      />

      <WebdavConnectionModal
        isOpen={connModalOpen}
        editingConn={editingConn}
        mutationBusy={mutationBusy}
        connProvider={connProvider}
        dav={dav}
        oauth={oauth}
        connNameInput={connNameInput}
        connUrlInput={connUrlInput}
        connUserInput={connUserInput}
        connPassInput={connPassInput}
        credential={credential}
        editPasswordPolicy={editPasswordPolicy}
        connFormRef={connFormRef}
        connErrorId={connErrorId}
        connValidation={connValidation}
        onClose={handleCloseConnModal}
        onSave={() => void handleSaveConnection()}
        onProviderChange={(next) => {
          setConnProvider(next);
          setCredential('');
          setConnPassInput('');
          setConnUserInput('');
          setConnUrlInput('');
          connValidation.reset();
        }}
        onNameChange={(value) => {
          setConnNameInput(value);
          connValidation.clearFieldError('name');
        }}
        onUrlChange={(value) => {
          setConnUrlInput(value);
          connValidation.clearFieldError('url');
        }}
        onUserChange={(value) => {
          setConnUserInput(value);
          connValidation.clearFieldError('user');
        }}
        onPassChange={(value) => {
          setConnPassInput(value);
          connValidation.clearFieldError('pass');
        }}
        onCredentialChange={(value) => {
          setCredential(value);
          connValidation.clearFieldError('credential');
        }}
      />

      <ConfirmActionModal {...confirmAction.modalProps} />
    </div>
  );
};
