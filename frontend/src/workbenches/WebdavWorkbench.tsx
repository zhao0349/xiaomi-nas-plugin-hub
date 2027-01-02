import React, { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { WebdavSharePanel } from './WebdavSharePanel';
import { WebdavRemotePanel } from './WebdavRemotePanel';
import { WebdavDownloadPicker } from './WebdavDownloadPicker';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { ConfirmActionModal, useConfirmAction } from '../components/ConfirmActionModal';
import {
  getActiveElementInRoot,
  resolveNeighborItemIds,
  scheduleFocusAfterRemoval,
} from '../components/useModalKeyboardFocus';
import { FolderBrowserModal } from '../components/FolderBrowserModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { WorkbenchListState } from '../components/WorkbenchListState';
import { HyperGlassTextarea } from '../components/HyperGlassTextarea';
import { TransferRouteSummary } from '../components/TransferRouteSummary';
import { useToast } from '../components/NotificationCenterProvider';
import {
  SegmentedControl,
  SegmentedTabPanel,
} from '../components/SegmentedControl';
import {
  formatBackendUnavailableMessage,
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';
import { useVisibilityPolling } from '../lib/visibilityPolling';
import { validateHttpUrl } from '../utils/formValidators';
import {
  scheduleFocusFirstInvalidField,
  useFormValidation,
} from '../lib/useFormValidation';
import type { AdaptivePickerOption } from '../lib/pickerState';
import { EMPTY_NAS_DIRECTORIES, mergeDirectoryOptions } from '../lib/folderBrowserState';
import {
  canSaveWebdavTask,
  computeWebdavRouteSummary,
  createInitialWebdavTaskForm,
  resolveWebdavEditPasswordPolicy,
  setWebdavConnection,
  setWebdavDirection,
  setWebdavDirectoryPath,
  type WebdavConnection,
  type WebdavDirection,
  type WebdavProvider,
  type WebdavTaskFormState,
  WEBDAV_SCHEDULE_OPTIONS,
} from '../lib/pluginWorkbenches';

interface SavedWebdavTask {
  id: string;
  name: string;
  direction: WebdavDirection;
  connectionId: string;
  nasPath: string;
  remotePath: string;
  scheduleLabel: string;
  routeSummaryText: string;
  status?: string;
  lastRunText?: string;
}

const PROVIDERS: Record<WebdavProvider, string> = {
  webdav: 'WebDAV', openlist: 'OpenList', onedrive: 'OneDrive', drive: 'Google Drive',
  pikpak: 'PikPak', huaweidrive: '华为云空间',
};
const PROVIDER_OPTIONS = (Object.keys(PROVIDERS) as WebdavProvider[])
  .map((value): AdaptivePickerOption<WebdavProvider> => ({ value, label: PROVIDERS[value] }));

function usesDav(provider?: WebdavProvider) {
  return !provider || provider === 'webdav' || provider === 'openlist';
}

interface RawBackendWebdavConnection {
  provider?: WebdavProvider;
  id: string;
  name: string;
  url: string;
  username?: string;
  hasPassword?: boolean;
}

function readConnection(connection: RawBackendWebdavConnection): WebdavConnection {
  return {
    id: String(connection.id),
    name: String(connection.name),
    provider: connection.provider ?? 'webdav',
    url: String(connection.url ?? ''),
    username: String(connection.username ?? ''),
    hasPassword: Boolean(connection.hasPassword),
    directories: ['/'],
  };
}

function sameDirectoryEndpoint(left: WebdavConnection | null, right: WebdavConnection | null) {
  return left?.id === right?.id && left?.url === right?.url && left?.username === right?.username;
}

export function formatWebdavConnectionMeta(conn: Pick<WebdavConnection, 'url' | 'username'>): {
  url: string;
  username: string;
  showSeparator: boolean;
} {
  const url = conn.url.trim();
  const username = conn.username.trim();
  return { url, username, showSeparator: Boolean(url && username) };
}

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
  const taskValidation = useFormValidation<'name' | 'connection' | 'nasPath' | 'remotePath'>();
  const [connModalOpen, setConnModalOpen] = useState(false);
  const [editingConn, setEditingConn] = useState<WebdavConnection | null>(null);
  const connFormRef = useRef<HTMLDivElement | null>(null);
  const connErrorId = useId();
  const connValidation = useFormValidation<'name' | 'url' | 'user' | 'pass' | 'credential'>();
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

  // Category III Dual-line options for remote WebDAV connections (Name + Full URL)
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
      setFormState((prev) => prev.remotePath ? { ...prev, remotePath: '' } : prev);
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
      // Child modal or save request is active; do not close parent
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
      const msg = '请填写传输任务名称。';
      taskValidation.setFieldErrors({ name: msg }, null, true);
      scheduleFocusFirstInvalidField(() => taskFormRef.current);
      return;
    }
    if (!formState.connectionId) {
      const msg = '请先选择远程连接节点。';
      taskValidation.setFieldErrors({ connection: msg }, null, true);
      scheduleFocusFirstInvalidField(() => taskFormRef.current);
      return;
    }
    if (!formState.nasPath.trim()) {
      const msg = '请先选择 NAS 目录。';
      taskValidation.setFieldErrors({ nasPath: msg }, null, true);
      scheduleFocusFirstInvalidField(() => taskFormRef.current);
      return;
    }
    if (!formState.remotePath.trim() || !canSave) {
      const msg = '请先填写或选择远程路径。';
      taskValidation.setFieldErrors({ remotePath: msg }, null, true);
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
        const run = await workbenchApiPost(ctx, '/api/tasks/action', { taskId: res.data.task.id, action: 'run_now' });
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
      const msg = '请填写远程连接名称。';
      connValidation.setFieldErrors({ name: msg }, null, true);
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
      const msg = '请粘贴 rclone 授权配置。';
      connValidation.setFieldErrors({ credential: msg }, null, true);
      scheduleFocusFirstInvalidField(() => connFormRef.current);
      return;
    }
    if (connProvider === 'pikpak' && !trimmedUser) {
      const msg = '请填写 PikPak 账号。';
      connValidation.setFieldErrors({ user: msg }, null, true);
      scheduleFocusFirstInvalidField(() => connFormRef.current);
      return;
    }
    if (connProvider === 'pikpak' && !editingConn && !connPassInput) {
      const msg = '请填写 PikPak 登录密码。';
      connValidation.setFieldErrors({ pass: msg }, null, true);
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
          ? prev.map((conn) => conn.id === saved.id ? saved : conn)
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
        ? {
            target: 'remote',
            connectionId: targetConnId,
            parentPath,
            name,
          }
        : {
            target: 'nas',
            parentPath,
            name,
          };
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
      const merged = mergeDirectoryOptions(nasDirectories, dirs, {
        preservePaths: [createdPath],
      });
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
          <>
      {actionError ? (
        <div className="hg-modal-danger-box" role="alert" data-testid="webdav-action-error">
          {actionError}
        </div>
      ) : null}
      <section className="hg-dm-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="webdav-lock" size={18} />
            </span>
            <div>
              <h2 className="hg-dm-panel-title">网盘与 WebDAV 传输</h2>
            </div>
          </div>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
            <button
              type="button"
              className="hg-btn"
              disabled={loadingStatus || mutationBusy}
              onClick={() => void fetchLiveStatus()}
              data-testid="webdav-refresh-btn"
            >
              <HyperGlassIcon name="refresh" size={14} className={loadingStatus ? 'hg-spin' : ''} />
              <span>{loadingStatus ? '正在刷新…' : '刷新状态'}</span>
            </button>
            <button
              id="webdav-open-conn-modal-btn"
              type="button"
              className="hg-btn"
              onClick={handleOpenCreateConnModal}
              data-testid="webdav-open-conn-modal-btn"
            >
              <HyperGlassIcon name="plus" size={15} />
              <span>添加远程连接</span>
            </button>
            <button
              id="webdav-open-task-modal-btn"
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => {
                taskValidation.reset();
                setTaskModalOpen(true);
              }}
              data-testid="webdav-open-task-modal-btn"
            >
              <HyperGlassIcon name="plus" size={15} />
              <span>新建传输任务</span>
            </button>
          </div>
        </div>

      </section>

      {/* Remote WebDAV Connections */}
      {availableConnections.length > 0 ? (
        <section className="hg-dm-panel">
          <div className="hg-dm-panel-head">
            <h2 className="hg-dm-panel-title">远程连接</h2>
            <span className="hg-dm-status-pill hg-pill-system">{availableConnections.length} 个节点</span>
          </div>
          <div className="hg-dm-docker-list">
            {availableConnections.map((conn) => (
              <div key={conn.id} className="hg-dm-docker-row">
                <div className="hg-dm-docker-main">
                  <div className="hg-dm-docker-title-row">
                    <span className="hg-dm-docker-name">{conn.name}</span>
                    <span className="hg-dm-status-pill hg-pill-ok">
                      {PROVIDERS[conn.provider ?? 'webdav']}
                    </span>
                  </div>
                  {(() => {
                    const meta = formatWebdavConnectionMeta(conn);
                    if (!meta.url && !meta.username) {
                      return null;
                    }
                    return (
                      <div className="hg-dm-docker-meta hg-tabular-nums">
                        {meta.url ? <span>{meta.url}</span> : null}
                        {meta.showSeparator ? <span>·</span> : null}
                        {meta.username ? <span>账号：{meta.username}</span> : null}
                      </div>
                    );
                  })()}
                </div>
                <div className="hg-wb-actions">
                  <button
                    id={`webdav-edit-conn-${conn.id}`}
                    type="button"
                    className="hg-btn hg-btn-sm"
                    disabled={mutationBusy}
                    onClick={() => handleOpenEditConnModal(conn)}
                    data-testid={`webdav-edit-conn-${conn.id}`}
                  >
                    编辑
                  </button>
                  <button
                    id={`webdav-delete-conn-${conn.id}`}
                    type="button"
                    className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                    disabled={mutationBusy}
                    onClick={() => {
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
                    }}
                    data-testid={`webdav-delete-conn-${conn.id}`}
                  >
                    删除连接
                  </button>
                </div>
              </div>
            ))}
          </div>
        </section>
      ) : null}

      {/* Saved WebDAV Tasks */}
      <section className="hg-dm-panel">
        <div className="hg-dm-panel-head">
          <h2 className="hg-dm-panel-title">传输任务</h2>
          <span className="hg-dm-status-pill hg-pill-ok">{savedTasks.length} 个任务</span>
        </div>

        <div className="hg-dm-docker-list" data-testid="webdav-saved-tasks">
          <WorkbenchListState
            isLoading={loadingStatus}
            isLoaded={settingsLoaded}
            isEmpty={savedTasks.length === 0}
            loadingText="正在读取 WebDAV 传输任务…"
            errorText="未读取 · 待连接。请刷新以读取传输任务。"
            emptyText={
              poolReady
                ? '添加网盘或 WebDAV 连接后，可新建任务下载文件或复制目录。'
                : '已连接 WebDAV 服务端 · 数据存储池暂未就绪（/nas/pool0）。'
            }
            testId="webdav-live-empty-state"
          >
            {savedTasks.map((task) => (
            <div
              key={task.id}
              className="hg-dm-docker-row"
              data-testid={`webdav-task-row-${task.id}`}
            >
              <div className="hg-dm-docker-main">
                <div className="hg-dm-docker-title-row">
                  <span className="hg-dm-docker-name">{task.name}</span>
                  <span className="hg-dm-status-pill hg-pill-system">
                    {task.direction === 'upload' ? 'NAS → 远程 · 上传' : '远程 → NAS · 下载'}
                  </span>
                </div>
                <div className="hg-dm-docker-meta hg-tabular-nums">
                  <span>路径：{task.routeSummaryText}</span>
                  <span>·</span>
                  <span>计划：{task.scheduleLabel}</span>
                  {task.lastRunText ? (
                    <>
                      <span>·</span>
                      <span>{task.lastRunText}</span>
                    </>
                  ) : null}
                </div>
              </div>
              <div className="hg-wb-actions">
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-primary"
                  disabled={mutationBusy || task.status === 'running'}
                  onClick={() => void handleTaskAction(task.id, 'run_now', task.name)}
                  data-testid={`webdav-run-task-${task.id}`}
                >
                  {task.status === 'running' ? '同步中…' : '立即同步'}
                </button>
                <button
                  id={`webdav-delete-task-${task.id}`}
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                  disabled={mutationBusy || task.status === 'running'}
                  onClick={() => {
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
                  }}
                  data-testid={`webdav-delete-task-${task.id}`}
                >
                  删除
                </button>
              </div>
            </div>
          ))}
          </WorkbenchListState>
        </div>
      </section>
          </>
        ) : null}
      </SegmentedTabPanel>

      {/* Parent Modal: WebDAV Backup Task Modal (§3.3 Nested Modal & Connection Reset Contract) */}
      <HyperGlassModal
        isOpen={taskModalOpen}
        modalId="webdav-parent-task-modal"
        title="新建传输任务"
        subtitle="选择连接、传输方向和保存位置"
        size="wide"
        coveredByNestedModal={folderPickerTarget !== null || downloadPickerOpen}
        closeDisabled={mutationBusy}
        triggerElementId="webdav-open-task-modal-btn"
        backdropTestId="webdav-task-modal-overlay"
        dialogTestId="webdav-task-modal"
        closeAriaLabel="关闭新建任务弹窗"
        closeTestId="webdav-task-modal-close"
        onClose={handleCloseParentTaskModal}
        footerError={taskValidation.activeError}
        footerErrorId={taskErrorId}
        footerErrorTestId="webdav-task-modal-error"
        footer={({ onRequestClose }) => (
          <>
            <button
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={onRequestClose}
              data-testid="webdav-task-cancel-btn"
            >
              取消
            </button>
            {formState.direction === 'download' && (
              <button
                type="button"
                className="hg-btn"
                disabled={mutationBusy}
                onClick={() => void handleSaveTask(true)}
                data-testid="webdav-task-save-run-btn"
              >
                保存并立即下载
              </button>
            )}
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={mutationBusy}
              onClick={() => void handleSaveTask()}
              data-testid="webdav-task-save-btn"
            >
              保存任务
            </button>
          </>
        )}
      >
              <div ref={taskFormRef} className="hg-workbench-stack" style={{ gap: 14 }}>
                <div>
                  <label className="hg-field-label" htmlFor="webdav-task-name-input">
                    任务名称
                  </label>
                  <input
                    id="webdav-task-name-input"
                    type="text"
                    className="hg-input"
                    value={formState.name}
                    {...taskValidation.getFieldAriaProps('name', { errorId: taskErrorId })}
                    onChange={(e) => {
                      taskValidation.clearFieldError('name');
                      setFormState((prev) => ({ ...prev, name: e.target.value }));
                    }}
                    data-testid="webdav-task-name-input"
                  />
                </div>

                {/* Category I SegmentedControl: Backup Direction */}
                <div>
                  <span className="hg-field-label">备份方向</span>
                  <SegmentedControl
                    role="radiogroup"
                    ariaLabel="备份方向"
                    dataTestId="webdav-direction-segmented"
                    layout="equal"
                    wrapOnCompact
                    value={formState.direction}
                    onChange={(nextId) => {
                      taskValidation.setFormError(null);
                      if (nextId === 'upload' && remoteKind === 'file') {
                        setRemoteKind('directory');
                        setFormState((prev) => ({ ...prev, direction: 'upload', remotePath: '' }));
                      } else {
                        setFormState((prev) => setWebdavDirection(prev, nextId as WebdavDirection));
                      }
                    }}
                    options={[
                      ...(usesDav(activeConnection?.provider) ? [{
                        id: 'upload',
                        label: 'NAS → 远程 · 上传',
                        testId: 'webdav-direction-upload',
                      }] : []),
                      {
                        id: 'download',
                        label: '远程 → NAS · 下载',
                        testId: 'webdav-direction-download',
                      },
                    ]}
                  />
                </div>

                {/* Category III AdaptivePicker: Remote Connection (Name + Full URL) */}
                <WorkbenchListState
                  isLoading={loadingStatus}
                  isLoaded={settingsLoaded}
                  isEmpty={availableConnections.length === 0}
                  loadingText="正在读取远程 WebDAV 连接节点…"
                  errorText="尚未获取到已配置的远程 WebDAV 连接节点，请刷新重试。"
                  emptyText="当前暂无已配置的远程 WebDAV 连接节点，请先在主页面添加远程连接。"
                  testId="webdav-live-no-connections-notice"
                />
                <AdaptivePicker
                  label="远程连接"
                  sheetTitle="选择远程 WebDAV 连接"
                  variant="dual-line"
                  options={connectionPickerOptions}
                  value={formState.connectionId}
                  {...taskValidation.getFieldAriaProps('connection', { errorId: taskErrorId })}
                  onChange={(nextConnId) => {
                    taskValidation.clearFieldError('connection');
                    setFormState((prev) =>
                      setWebdavConnection(prev, nextConnId, availableConnections),
                    );
                  }}
                  testId="webdav-connection-picker"
                />

                {/* NAS Directory Selector Row */}
                <div>
                  <label className="hg-field-label" htmlFor="webdav-nas-path-input">
                    NAS 目录
                  </label>
                  <div className="hg-folder-new-row">
                    <input
                      id="webdav-nas-path-input"
                      type="text"
                      readOnly
                      className="hg-input hg-tabular-nums"
                      value={formState.nasPath}
                      placeholder="请选择 NAS 目录"
                      {...taskValidation.getFieldAriaProps('nasPath', { errorId: taskErrorId })}
                      data-testid="webdav-nas-path-input"
                    />
                    <button
                      id="webdav-select-nas-dir-btn"
                      type="button"
                      className="hg-btn"
                      onClick={() => {
                        setFolderPickerTarget('nas');
                        void handleBrowseDirectories('nas');
                      }}
                      data-testid="webdav-select-nas-dir-btn"
                    >
                      选择目录…
                    </button>
                  </div>
                </div>

                {/* Remote Directory Selector Row (Reset on connection switch) */}
                <div>
                  <label className="hg-field-label" htmlFor="webdav-remote-path-input">
                    {formState.direction === 'download' ? '远程文件或目录' : '远程目录'} ({activeConnection ? activeConnection.name : '待连接远程节点'})
                  </label>
                  <div className="hg-folder-new-row">
                    <input
                      id="webdav-remote-path-input"
                      type="text"
                      className="hg-input hg-tabular-nums"
                      value={formState.remotePath}
                      {...taskValidation.getFieldAriaProps('remotePath', { errorId: taskErrorId })}
                      onChange={(e) => {
                        setRemoteKind('directory');
                        taskValidation.clearFieldError('remotePath');
                        setFormState((prev) => ({ ...prev, remotePath: e.target.value }));
                      }}
                      placeholder={formState.remotePlaceholder}
                      data-testid="webdav-remote-path-input"
                    />
                    <button
                      id="webdav-select-remote-dir-btn"
                      type="button"
                      className="hg-btn"
                      disabled={!activeConnection}
                      onClick={() => {
                        if (activeConnection && formState.direction === 'download') {
                          setDownloadPickerOpen(true);
                        } else if (activeConnection) {
                          setFolderPickerTarget('remote');
                          void handleBrowseDirectories('remote', '/');
                        }
                      }}
                      data-testid="webdav-select-remote-dir-btn"
                    >
                      {formState.direction === 'download' ? '浏览文件…' : '选择目录…'}
                    </button>
                  </div>
                </div>

                {/* Category II AdaptivePicker: Schedule Frequency */}
                <AdaptivePicker
                  label="计划频率"
                  sheetTitle="选择计划频率"
                  variant="wheel"
                  options={WEBDAV_SCHEDULE_OPTIONS}
                  value={formState.schedule}
                  onChange={(nextSchedule) =>
                    setFormState((prev) => ({ ...prev, schedule: nextSchedule }))
                  }
                  testId="webdav-schedule-picker"
                />

                {/* Live Route Summary Box (§3.3) */}
                <TransferRouteSummary
                  headerLabel="同步方向"
                  sourceLabel="来源 (Source)"
                  destinationLabel="目的地 (Destination)"
                  directionLabel={routeSummary.directionLabel}
                  source={routeSummary.source}
                  destination={routeSummary.destination}
                  sourcePending={routeSummary.source === '待选择'}
                  destinationPending={routeSummary.destination === '待选择'}
                  statusHint={
                    !activeConnection
                      ? '请先配置并选择远程连接'
                      : !formState.nasPath.trim()
                        ? '请先选择 NAS 目录'
                        : !formState.remotePath.trim()
                          ? formState.remotePlaceholder || '请先选择或填写远程目录'
                          : null
                  }
                  testId="webdav-route-summary"
                  directionTestId="webdav-summary-direction"
                  sourceTestId="webdav-summary-source"
                  destinationTestId="webdav-summary-destination"
                />
              </div>
      </HyperGlassModal>

      {downloadPickerOpen && activeConnection && <WebdavDownloadPicker connection={activeConnection}
        onClose={() => setDownloadPickerOpen(false)}
        onChoose={(path, kind) => {
          taskValidation.clearFieldError('remotePath');
          if (kind === 'file' && !formState.name.trim()) {
            taskValidation.clearFieldError('name');
          }
          setFormState((prev) => ({
            ...prev,
            remotePath: path,
            name: kind === 'file' && !prev.name.trim()
              ? path.slice(path.lastIndexOf('/') + 1) : prev.name,
          }));
          setRemoteKind(kind);
          setDownloadPickerOpen(false);
        }} />}

      {/* Remote WebDAV Connection Modal */}
      <HyperGlassModal
        isOpen={connModalOpen}
        modalId="webdav-connection-modal"
        title={editingConn ? `编辑远程 ${PROVIDERS[connProvider]} 连接` : '添加网盘或 WebDAV 连接'}
        subtitle="凭据保存在 NAS 的专用文件中，文件权限为 0600。保存后可通过浏览文件验证授权。"
        triggerElementId={
          editingConn ? `webdav-edit-conn-${editingConn.id}` : 'webdav-open-conn-modal-btn'
        }
        closeDisabled={mutationBusy}
        backdropTestId="webdav-conn-modal-overlay"
        dialogTestId="webdav-conn-modal"
        closeAriaLabel={editingConn ? '关闭编辑连接弹窗' : '关闭添加连接弹窗'}
        onClose={handleCloseConnModal}
        footerError={connValidation.activeError}
        footerErrorId={connErrorId}
        footerErrorTestId="webdav-conn-modal-error"
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={mutationBusy}
              onClick={() => void handleSaveConnection()}
              data-testid="webdav-conn-save-btn"
            >
              {mutationBusy ? '正在保存…' : editingConn ? '保存修改' : '保存连接'}
            </button>
          </>
        )}
      >
              <div ref={connFormRef} className="hg-workbench-stack" style={{ gap: 12 }}>
                <div>
                  <label className="hg-field-label" htmlFor="webdav-conn-provider">服务类型</label>
                  <AdaptivePicker<WebdavProvider>
                    id="webdav-conn-provider"
                    sheetTitle="选择服务类型"
                    variant="dual-line"
                    options={PROVIDER_OPTIONS}
                    value={connProvider}
                    disabled={mutationBusy || !!editingConn}
                    onChange={(next) => { setConnProvider(next); setCredential(''); setConnPassInput(''); setConnUserInput(''); setConnUrlInput(''); connValidation.reset(); }}
                    testId="webdav-conn-provider-picker"
                  />
                </div>
                <div>
                  <label className="hg-field-label" htmlFor="webdav-conn-name-input">
                    连接名称
                  </label>
                  <input
                    id="webdav-conn-name-input"
                    type="text"
                    className="hg-input"
                    placeholder="例如：家庭备份盘"
                    value={connNameInput}
                    disabled={mutationBusy}
                    {...connValidation.getFieldAriaProps('name', { errorId: connErrorId })}
                    onChange={(e) => {
                      setConnNameInput(e.target.value);
                      connValidation.clearFieldError('name');
                    }}
                  />
                </div>
                {dav && <div>
                  <label className="hg-field-label" htmlFor="webdav-conn-url-input">
                    WebDAV 服务地址
                  </label>
                  <input
                    id="webdav-conn-url-input"
                    type="url"
                    className="hg-input hg-tabular-nums"
                    placeholder={connProvider === 'openlist' ? 'https://openlist.example.com/dav/' : 'https://dav.example.com/webdav'}
                    value={connUrlInput}
                    disabled={mutationBusy}
                    {...connValidation.getFieldAriaProps('url', { errorId: connErrorId })}
                    onChange={(e) => {
                      setConnUrlInput(e.target.value);
                      connValidation.clearFieldError('url');
                    }}
                  />
                </div>}
                {!oauth && <><div>
                  <label className="hg-field-label" htmlFor="webdav-conn-user-input">
                    {dav ? '用户名（可选）' : 'PikPak 账号'}
                  </label>
                  <input
                    id="webdav-conn-user-input"
                    type="text"
                    className="hg-input"
                    value={connUserInput}
                    disabled={mutationBusy}
                    {...connValidation.getFieldAriaProps('user', { errorId: connErrorId })}
                    onChange={(e) => {
                      setConnUserInput(e.target.value);
                      connValidation.clearFieldError('user');
                    }}
                  />
                </div>
                <div>
                  <label className="hg-field-label" htmlFor="webdav-conn-pass-input">
                    访问密码 / 应用专用口令
                    {editPasswordPolicy.requiresPasswordReentry
                      ? '（需重新输入）'
                      : editPasswordPolicy.canKeepExistingPassword ? '（留空可保留原密码）' : '（可选）'}
                  </label>
                  <input
                    id="webdav-conn-pass-input"
                    type="password"
                    className="hg-input"
                    placeholder={
                      editingConn
                        ? editPasswordPolicy.requiresPasswordReentry
                          ? '请重新输入访问密码'
                          : editPasswordPolicy.canKeepExistingPassword
                            ? '留空则保留当前已保存密码'
                            : '如需认证请输入密码'
                        : undefined
                    }
                    value={connPassInput}
                    disabled={mutationBusy}
                    {...connValidation.getFieldAriaProps('pass', { errorId: connErrorId })}
                    onChange={(e) => {
                      setConnPassInput(e.target.value);
                      connValidation.clearFieldError('pass');
                    }}
                  />
                  <div
                    className={`hg-field-hint${
                      editPasswordPolicy.requiresPasswordReentry ? ' is-warn' : ''
                    }`}
                    data-testid="webdav-conn-password-hint"
                  >
                    {dav ? editPasswordPolicy.hintText : '用 PikPak 账号和密码登录。'}
                  </div>
                </div></>}
                {oauth && <div>
                  <label className="hg-field-label" htmlFor="webdav-conn-credential-input">
                    授权配置{editingConn ? '（留空沿用原授权）' : ''}
                  </label>
                  <HyperGlassTextarea
                    id="webdav-conn-credential-input"
                    variant="code"
                    rows={5}
                    value={credential}
                    autoComplete="off"
                    spellCheck={false}
                    disabled={mutationBusy}
                    {...connValidation.getFieldAriaProps('credential', { errorId: connErrorId })}
                    onChange={(e) => {
                      setCredential(e.target.value);
                      connValidation.clearFieldError('credential');
                    }}
                  />
                  <div className="hg-field-hint">在电脑运行 rclone config，新建 {PROVIDERS[connProvider]} 连接并按提示授权。运行 rclone config show 连接名称，将该连接的配置粘贴到这里。</div>
                </div>}
              </div>
      </HyperGlassModal>

      {/* Child Modal: Nested FolderBrowserModal on top of WebDAV Task Modal */}
      {taskModalOpen &&
      folderPickerTarget !== null &&
      (folderPickerTarget === 'nas' || activeConnection !== null) ? (
        <FolderBrowserModal
          key={folderPickerTarget === 'remote' ? activeConnection?.id : 'nas'}
          modalId="webdav-nested-folder-browser"
          title={
            folderPickerTarget === 'nas'
              ? '选择 NAS 目录'
              : `选择「${activeConnection?.name ?? '远程连接'}」目录`
          }
          storageLabel={
            folderPickerTarget === 'nas'
              ? '小米 NAS 本地存储池'
              : `${activeConnection?.name ?? '远程连接'} (${activeConnection?.url ?? ''})`
          }
          directories={
            folderPickerTarget === 'nas'
              ? nasDirectories
              : remoteDirectories
          }
          initialPath={
            folderPickerTarget === 'nas'
              ? formState.nasPath
              : formState.remotePath || activeConnection?.directories[0] || '/'
          }
          rootPath={folderPickerTarget === 'remote' ? '/' : undefined}
          triggerElementId={
            folderPickerTarget === 'nas'
              ? 'webdav-select-nas-dir-btn'
              : 'webdav-select-remote-dir-btn'
          }
          isTopModal={true}
          loadingDirectories={loadingDirectories}
          loadError={dirLoadError}
          onBrowseDirectory={(dir) => void handleBrowseDirectories(folderPickerTarget, dir)}
          onCreateSubfolder={handleCreateSubfolder}
          onCancel={() => setFolderPickerTarget(null)}
          onConfirm={(selectedPath) => {
            const target = folderPickerTarget;
            setFolderPickerTarget(null);
            taskValidation.clearFieldError(target === 'nas' ? 'nasPath' : 'remotePath');
            if (target === 'remote') {
              setRemoteKind('directory');
            }
            setFormState((prev) => setWebdavDirectoryPath(prev, target, selectedPath));
          }}
        />
      ) : null}

      <ConfirmActionModal {...confirmAction.modalProps} />
    </div>
  );
};
