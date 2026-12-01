import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { FolderBrowserModal } from '../components/FolderBrowserModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { SegmentedControl } from '../components/SegmentedControl';
import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';
import {
  type AdaptivePickerOption,
  canSaveWebdavTask,
  computeWebdavRouteSummary,
  createInitialWebdavTaskForm,
  DEFAULT_NAS_DIRECTORIES,
  EMPTY_NAS_DIRECTORIES,
  formatWorkbenchMutationFeedback,
  mergeDirectoryOptions,
  resolveWebdavEditPasswordPolicy,
  SEED_WEBDAV_CONNECTIONS,
  setWebdavConnection,
  setWebdavDirection,
  setWebdavDirectoryPath,
  WEBDAV_SCHEDULE_OPTIONS,
  type WebdavConnection,
  type WebdavDirection,
  type WebdavTaskFormState,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';

export interface WebdavWorkbenchProps {
  executionMode?: WorkbenchExecutionMode;
}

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

interface RawBackendWebdavConnection {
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
    url: String(connection.url),
    username: String(connection.username ?? ''),
    hasPassword: Boolean(connection.hasPassword),
    directories: ['/'],
  };
}

function sameDirectoryEndpoint(left: WebdavConnection | null, right: WebdavConnection | null) {
  return left?.id === right?.id && left?.url === right?.url && left?.username === right?.username;
}

const SEED_WEBDAV_TASKS: SavedWebdavTask[] = [
  {
    id: 'webdav-task-seed-1',
    name: '家庭相册夜间同步',
    direction: 'upload',
    connectionId: 'conn-home',
    nasPath: '/nas/pool0/u10001/data/Photos',
    remotePath: '/Backup/Photos',
    scheduleLabel: '每 6 小时',
    routeSummaryText: 'NAS (/nas/pool0/u10001/data/Photos) → 家庭备份盘 (/Backup/Photos)',
  },
];

export const WebdavWorkbench: React.FC<WebdavWorkbenchProps> = ({
  executionMode = 'live',
}) => {
  const [liveConnections, setLiveConnections] = useState<WebdavConnection[]>([]);
  const [demoConnections, setDemoConnections] = useState<WebdavConnection[]>(() => [
    ...SEED_WEBDAV_CONNECTIONS,
  ]);
  const availableConnections = useMemo(
    () => (executionMode === 'demo' ? demoConnections : liveConnections),
    [demoConnections, executionMode, liveConnections],
  );
  const [httpsEnabled, setHttpsEnabled] = useState(() => executionMode === 'demo');
  const [readOnlyGuest, setReadOnlyGuest] = useState(false);
  const [settingsLoaded, setSettingsLoaded] = useState<boolean>(() => executionMode === 'demo');
  const [poolReady, setPoolReady] = useState<boolean>(() => executionMode === 'demo');
  const [nasDirectories, setNasDirectories] = useState<readonly string[]>(() =>
    executionMode === 'demo' ? DEFAULT_NAS_DIRECTORIES : EMPTY_NAS_DIRECTORIES,
  );
  const [remoteDirectories, setRemoteDirectories] = useState<readonly string[]>(EMPTY_NAS_DIRECTORIES);
  const [loadingDirectories, setLoadingDirectories] = useState<boolean>(false);
  const [dirLoadError, setDirLoadError] = useState<string | null>(null);
  const dirBrowseSeqRef = useRef(0);
  const remoteConnection = useRef<WebdavConnection | null>(null);
  const statusRequest = useRef(0);
  const [loadingStatus, setLoadingStatus] = useState<boolean>(false);
  const [mutationBusy, setMutationBusy] = useState<boolean>(false);
  const [taskModalOpen, setTaskModalOpen] = useState(false);
  const [connModalOpen, setConnModalOpen] = useState(false);
  const [editingConn, setEditingConn] = useState<WebdavConnection | null>(null);
  const [connModalError, setConnModalError] = useState<string | null>(null);
  const [connNameInput, setConnNameInput] = useState('');
  const [connUrlInput, setConnUrlInput] = useState('');
  const [connUserInput, setConnUserInput] = useState('');
  const [connPassInput, setConnPassInput] = useState('');
  const [folderPickerTarget, setFolderPickerTarget] = useState<'nas' | 'remote' | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [formState, setFormState] = useState<WebdavTaskFormState>(() =>
    createInitialWebdavTaskForm(executionMode === 'demo' ? SEED_WEBDAV_CONNECTIONS : []),
  );
  const [savedTasks, setSavedTasks] = useState<SavedWebdavTask[]>(() =>
    executionMode === 'demo' ? SEED_WEBDAV_TASKS : [],
  );

  const fetchLiveStatus = useCallback(
    async (opts?: { signal?: AbortSignal; clearNotice?: boolean; tasksOnly?: boolean }) => {
      if (executionMode !== 'live' || typeof window === 'undefined') {
        return false;
      }
      const ctx = resolveWorkbenchRuntimeContext('webdav');
      if (!ctx) {
        return false;
      }
      // A background task read must never supersede a manual refresh or a mutation readback.
      const request = opts?.tasksOnly ? statusRequest.current : ++statusRequest.current;
      if (!opts?.tasksOnly) setLoadingStatus(true);
      try {
        const res = await workbenchApiGet<{
          ok?: boolean;
          poolReady?: boolean;
          settings?: { httpsEnabled?: boolean; readOnlyGuest?: boolean };
          connections?: RawBackendWebdavConnection[];
          tasks?: SavedWebdavTask[];
          nasDirectories?: string[];
        }>(ctx, '/api/status', { signal: opts?.signal });
        if (opts?.signal?.aborted || request !== statusRequest.current) {
          return false;
        }
        if (!res.ok || !res.data) {
          if (!opts?.tasksOnly) setNotice(res.error || '读取 WebDAV 服务端状态失败');
          return false;
        }
        setSavedTasks(Array.isArray(res.data.tasks) ? res.data.tasks : []);
        if (opts?.tasksOnly) return true;
        setSettingsLoaded(true);
        setPoolReady(Boolean(res.data.poolReady));
        if (res.data.settings) {
          setHttpsEnabled(Boolean(res.data.settings.httpsEnabled));
          setReadOnlyGuest(Boolean(res.data.settings.readOnlyGuest));
        }
        const mappedConns: WebdavConnection[] = Array.isArray(res.data.connections)
          ? res.data.connections.map(readConnection)
          : [];
        setLiveConnections(mappedConns);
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
        if (opts?.clearNotice !== false) {
          setNotice(null);
        }
        return true;
      } finally {
        if (!opts?.tasksOnly && !opts?.signal?.aborted && request === statusRequest.current) {
          setLoadingStatus(false);
        }
      }
    },
    [executionMode],
  );

  useEffect(() => {
    setSavedTasks(executionMode === 'demo' ? SEED_WEBDAV_TASKS : []);
    setLiveConnections([]);
    setDemoConnections([...SEED_WEBDAV_CONNECTIONS]);
    setHttpsEnabled(executionMode === 'demo');
    setReadOnlyGuest(false);
    setSettingsLoaded(executionMode === 'demo');
    setPoolReady(executionMode === 'demo');
    setNasDirectories(executionMode === 'demo' ? DEFAULT_NAS_DIRECTORIES : EMPTY_NAS_DIRECTORIES);
    setRemoteDirectories(EMPTY_NAS_DIRECTORIES);
    setTaskModalOpen(false);
    setConnModalOpen(false);
    setEditingConn(null);
    setConnModalError(null);
    setConnNameInput('');
    setConnUrlInput('');
    setConnUserInput('');
    setConnPassInput('');
    setFormState(
      createInitialWebdavTaskForm(executionMode === 'demo' ? SEED_WEBDAV_CONNECTIONS : []),
    );
    setFolderPickerTarget(null);
    setDirLoadError(null);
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

  const hasRunningTask = savedTasks.some((task) => task.status === 'running');
  useEffect(() => {
    if (executionMode !== 'live' || !hasRunningTask || loadingStatus || mutationBusy) return;
    const controller = new AbortController();
    const poll = async () => {
      if (!document.hidden) {
        await fetchLiveStatus({ signal: controller.signal, tasksOnly: true });
      }
      if (!controller.signal.aborted) timer = window.setTimeout(poll, 2500);
    };
    let timer = window.setTimeout(poll, 2500);
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [executionMode, fetchLiveStatus, hasRunningTask, loadingStatus, mutationBusy]);

  const handleToggleHttps = async (nextValue: boolean) => {
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        '切换 WebDAV HTTPS 加密访问 (端口 5006)',
        `已${nextValue ? '启用' : '关闭'} WebDAV HTTPS 加密访问`,
      );
      setNotice(feedback.message);
      setHttpsEnabled(nextValue);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      setNotice(
        formatWorkbenchMutationFeedback('live', '切换 WebDAV HTTPS 加密访问偏好', '').message,
      );
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; settings?: { httpsEnabled?: boolean } }>(
        ctx,
        '/api/settings',
        { httpsEnabled: nextValue },
      );
      if (!res.ok || !res.data?.settings) {
        setNotice(res.error || '更新 WebDAV HTTPS 偏好失败');
        return;
      }
      setSettingsLoaded(true);
      setHttpsEnabled(Boolean(res.data.settings.httpsEnabled));
      setNotice(`已保存 WebDAV HTTPS 访问偏好为${res.data.settings.httpsEnabled ? '启用' : '关闭'}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleToggleReadOnlyGuest = async (nextValue: boolean) => {
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        '切换 WebDAV 家庭访客只读沙箱权限',
        `已${nextValue ? '启用' : '关闭'}家庭访客只读沙箱权限`,
      );
      setNotice(feedback.message);
      setReadOnlyGuest(nextValue);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      setNotice(
        formatWorkbenchMutationFeedback('live', '切换 WebDAV 家庭访客只读偏好', '').message,
      );
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean; settings?: { readOnlyGuest?: boolean } }>(
        ctx,
        '/api/settings',
        { readOnlyGuest: nextValue },
      );
      if (!res.ok || !res.data?.settings) {
        setNotice(res.error || '更新家庭访客只读权限偏好失败');
        return;
      }
      setSettingsLoaded(true);
      setReadOnlyGuest(Boolean(res.data.settings.readOnlyGuest));
      setNotice(
        `已保存家庭访客只读沙箱偏好为${res.data.settings.readOnlyGuest ? '启用' : '关闭'}`,
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleOpenCreateConnModal = () => {
    setEditingConn(null);
    setConnModalError(null);
    setConnNameInput('');
    setConnUrlInput('');
    setConnUserInput('');
    setConnPassInput('');
    setConnModalOpen(true);
  };

  const handleOpenEditConnModal = (conn: WebdavConnection) => {
    setEditingConn(conn);
    setConnModalError(null);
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
    setConnModalError(null);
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
            description: conn.url,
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
    if (folderPickerTarget !== null) {
      // Child modal is on top; do not close parent
      return;
    }
    setTaskModalOpen(false);
  };

  const handleSaveTask = async () => {
    if (!canSave) {
      return;
    }
    if (executionMode !== 'live') {
      const feedback = formatWorkbenchMutationFeedback(
        executionMode,
        `保存 WebDAV 同步任务「${formState.name.trim()}」`,
        `已保存 WebDAV 同步任务「${formState.name.trim()}」`,
      );
      const scheduleLabel =
        WEBDAV_SCHEDULE_OPTIONS.find((item) => item.value === formState.schedule)?.label ??
        '每 6 小时';
      const nextTask: SavedWebdavTask = {
        id: `webdav-task-${Date.now()}`,
        name: formState.name.trim(),
        direction: formState.direction,
        connectionId: formState.connectionId,
        nasPath: formState.nasPath,
        remotePath: formState.remotePath,
        scheduleLabel,
        routeSummaryText: `${routeSummary.source} → ${routeSummary.destination}`,
      };
      setSavedTasks((prev) => [nextTask, ...prev]);
      setTaskModalOpen(false);
      setNotice(feedback.message);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      setTaskModalOpen(false);
      setNotice(
        formatWorkbenchMutationFeedback('live', `保存 WebDAV 同步任务「${formState.name.trim()}」`, '')
          .message,
      );
      return;
    }
    setMutationBusy(true);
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
        },
      );
      if (!res.ok || !res.data?.task) {
        setNotice(res.error || '保存 WebDAV 同步任务失败');
        return;
      }
      setTaskModalOpen(false);
      await fetchLiveStatus({ clearNotice: false });
      setNotice(`已保存 WebDAV 同步任务：${res.data.task.name}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleSaveConnection = async () => {
    const trimmedName = connNameInput.trim();
    const trimmedUrl = connUrlInput.trim();
    const trimmedUser = connUserInput.trim();
    if (!trimmedName || !trimmedUrl) {
      setConnModalError('请填写远程连接名称与 WebDAV 服务地址');
      return;
    }
    if (executionMode !== 'live') {
      if (editingConn && editPasswordPolicy.requiresPasswordReentry && !connPassInput) {
        setConnModalError(editPasswordPolicy.hintText);
        return;
      }
      if (editingConn) {
        const updatedConn: WebdavConnection = {
          ...editingConn,
          name: trimmedName,
          url: trimmedUrl,
          username: trimmedUser,
          hasPassword: Boolean(connPassInput) || (editPasswordPolicy.canKeepExistingPassword && Boolean(editingConn.hasPassword)),
        };
        setDemoConnections((prev) =>
          prev.map((item) => (item.id === editingConn.id ? updatedConn : item)),
        );
        setNotice(`[演示模拟] 已更新远程 WebDAV 连接：${trimmedName}（关联任务已保留）`);
      } else {
        const createdConn: WebdavConnection = {
          id: `conn-demo-${Date.now()}`,
          name: trimmedName,
          url: trimmedUrl,
          username: trimmedUser,
          hasPassword: Boolean(connPassInput),
          directories: ['/Backup'],
        };
        setDemoConnections((prev) => [...prev, createdConn]);
        setNotice(`[演示模拟] 已添加远程 WebDAV 连接节点：${trimmedName}`);
      }
      setConnNameInput('');
      setConnUrlInput('');
      setConnUserInput('');
      setConnPassInput('');
      setEditingConn(null);
      setConnModalError(null);
      setConnModalOpen(false);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      setConnModalError(
        formatWorkbenchMutationFeedback(
          'live',
          editingConn ? '编辑远程 WebDAV 连接' : '添加远程 WebDAV 连接',
          '',
        ).message,
      );
      return;
    }
    setMutationBusy(true);
    setConnModalError(null);
    try {
      const payload = {
        ...(editingConn ? { id: editingConn.id } : {}),
        name: trimmedName,
        url: trimmedUrl,
        username: trimmedUser,
        password: connPassInput,
      };
      const res = await workbenchApiPost<{ ok?: boolean; connection?: RawBackendWebdavConnection }>(
        ctx,
        '/api/connections',
        payload,
      );
      if (!res.ok || !res.data?.connection) {
        setConnModalError(res.error || '保存远程 WebDAV 连接失败');
        if (res.errorCode === 'CONNECTION_NOT_FOUND') {
          await fetchLiveStatus({ clearNotice: false });
        }
        return;
      }
      const saved = readConnection(res.data.connection);
      setLiveConnections((prev) =>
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
      setEditingConn(null);
      setConnModalError(null);
      setConnModalOpen(false);
      const refreshed = await fetchLiveStatus({ clearNotice: false });
      setNotice(refreshed ? savedNotice : `${savedNotice}。未能读取最新状态，请刷新重试。`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleDeleteConnection = async (connectionId: string, name: string) => {
    if (executionMode !== 'live') {
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/connections/delete', {
        id: connectionId,
      });
      if (!res.ok) {
        setNotice(res.error || '删除远程 WebDAV 连接失败');
        return;
      }
      await fetchLiveStatus({ clearNotice: false });
      setNotice(`已删除远程 WebDAV 连接：${name}`);
    } finally {
      setMutationBusy(false);
    }
  };

  const handleTaskAction = async (taskId: string, action: 'run_now' | 'delete', taskName: string) => {
    if (executionMode !== 'live') {
      if (action === 'delete') {
        setSavedTasks((prev) => prev.filter((t) => t.id !== taskId));
      }
      setNotice(`[演示模拟] 已${action === 'run_now' ? '触发同步' : '删除任务'}：${taskName}`);
      return;
    }
    const ctx = resolveWorkbenchRuntimeContext('webdav');
    if (!ctx) {
      return;
    }
    setMutationBusy(true);
    try {
      const res = await workbenchApiPost<{ ok?: boolean }>(ctx, '/api/tasks/action', {
        taskId,
        action,
      });
      if (!res.ok) {
        setNotice(res.error || '操作 WebDAV 任务失败');
        return;
      }
      await fetchLiveStatus({ clearNotice: false });
      setNotice(
        action === 'run_now' ? `已触发后台同步任务：${taskName}` : `已删除 WebDAV 任务：${taskName}`,
      );
    } finally {
      setMutationBusy(false);
    }
  };

  const handleBrowseDirectories = async (target: 'nas' | 'remote', parentPath?: string) => {
    if (executionMode !== 'live') {
      return;
    }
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
    <div className="hg-workbench-stack" data-testid="webdav-workbench">
      {notice ? (
        <div className="hg-modal-info-box" role="status" data-testid="webdav-workbench-notice">
          {notice}
        </div>
      ) : null}

      {/* HTTPS WebDAV Server & Multi-User Access Control */}
      <section className="hg-dm-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="webdav-lock" size={18} />
            </span>
            <div>
              <h3 className="hg-dm-panel-title">WebDAV 文件桥与双向同步任务</h3>
            </div>
          </div>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
            {executionMode === 'live' ? (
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
            ) : null}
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
              onClick={() => setTaskModalOpen(true)}
              data-testid="webdav-open-task-modal-btn"
            >
              <HyperGlassIcon name="plus" size={15} />
              <span>新建 WebDAV 备份任务</span>
            </button>
          </div>
        </div>

        <div className="hg-wb-grid-2">
          <label className="hg-ups-switch-label">
            <div className="hg-ups-switch-copy">
              <span className="hg-ups-switch-title">
                {executionMode === 'live' ? '本地共享 HTTPS 偏好' : '启用 HTTPS 加密访问 (端口 5006)'}
                {executionMode === 'live' ? (
                  <span
                    className={`hg-dm-status-pill ${settingsLoaded ? 'hg-pill-ok' : 'hg-pill-warn'}`}
                    style={{ marginLeft: 8 }}
                    data-testid="webdav-https-config-status"
                  >
                    {settingsLoaded ? '已同步偏好' : '未读取 · 待连接'}
                  </span>
                ) : null}
              </span>
              <span className="hg-ups-switch-note">
                {executionMode === 'live'
                  ? '当前版本支持远程 WebDAV 同步。本设置仅保存偏好，本地 5006 端口未开放。'
                  : '强制 TLS 1.3 传输加密，挂载地址：https://xiaomi-nas.local:5006/dav'}
              </span>
            </div>
            <span className="hg-ups-switch-control">
              <input
                type="checkbox"
                className="hg-ups-checkbox"
                checked={httpsEnabled}
                disabled={mutationBusy || (executionMode === 'live' && !settingsLoaded)}
                onChange={(e) => void handleToggleHttps(e.target.checked)}
                data-testid="webdav-https-checkbox"
              />
              <span className="hg-ups-slider" />
            </span>
          </label>

          <label className="hg-ups-switch-label">
            <div className="hg-ups-switch-copy">
              <span className="hg-ups-switch-title">
                家庭访客只读沙箱权限
                {executionMode === 'live' ? (
                  <span
                    className={`hg-dm-status-pill ${settingsLoaded ? 'hg-pill-ok' : 'hg-pill-warn'}`}
                    style={{ marginLeft: 8 }}
                    data-testid="webdav-guest-config-status"
                  >
                    {settingsLoaded ? '已同步偏好' : '未读取 · 待连接'}
                  </span>
                ) : null}
              </span>
              <span className="hg-ups-switch-note">
                {executionMode === 'live'
                  ? '保存本地共享的访客只读偏好。远程同步使用各连接配置的账号权限。'
                  : '限制 guest 账号仅可只读访问机主数据目录（/nas/pool0/<owner>/data），禁止删除与覆写'}
              </span>
            </div>
            <span className="hg-ups-switch-control">
              <input
                type="checkbox"
                className="hg-ups-checkbox"
                checked={readOnlyGuest}
                disabled={mutationBusy || (executionMode === 'live' && !settingsLoaded)}
                onChange={(e) => void handleToggleReadOnlyGuest(e.target.checked)}
                data-testid="webdav-readonly-guest-checkbox"
              />
              <span className="hg-ups-slider" />
            </span>
          </label>
        </div>
      </section>

      {/* Remote WebDAV Connections */}
      {availableConnections.length > 0 ? (
        <section className="hg-dm-panel">
          <div className="hg-dm-panel-head">
            <h3 className="hg-dm-panel-title">远程 WebDAV 连接节点</h3>
            <span className="hg-dm-status-pill hg-pill-system">{availableConnections.length} 个节点</span>
          </div>
          <div className="hg-dm-docker-list">
            {availableConnections.map((conn) => (
              <div key={conn.id} className="hg-dm-docker-row">
                <div className="hg-dm-docker-main">
                  <div className="hg-dm-docker-title-row">
                    <span className="hg-dm-docker-name">{conn.name}</span>
                    <span className="hg-dm-status-pill hg-pill-ok">
                      {conn.url.toLowerCase().startsWith('https://') ? 'HTTPS' : 'HTTP'}
                    </span>
                  </div>
                  <div className="hg-dm-docker-meta hg-tabular-nums">
                    <span>{conn.url}</span>
                    {conn.username ? (
                      <>
                        <span>·</span>
                        <span>账号：{conn.username}</span>
                      </>
                    ) : null}
                  </div>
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
                  {executionMode === 'live' ? (
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm hg-btn-danger"
                      disabled={mutationBusy}
                      onClick={() => void handleDeleteConnection(conn.id, conn.name)}
                      data-testid={`webdav-delete-conn-${conn.id}`}
                    >
                      删除连接
                    </button>
                  ) : null}
                </div>
              </div>
            ))}
          </div>
        </section>
      ) : null}

      {/* Saved WebDAV Tasks */}
      <section className="hg-dm-panel">
        <div className="hg-dm-panel-head">
          <h3 className="hg-dm-panel-title">已配置的 WebDAV 备份任务</h3>
          <span className="hg-dm-status-pill hg-pill-ok">{savedTasks.length} 个任务就绪</span>
        </div>

        <div className="hg-dm-docker-list" data-testid="webdav-saved-tasks">
          {savedTasks.length === 0 ? (
            <div className="hg-modal-info-box" data-testid="webdav-live-empty-state">
              {settingsLoaded
                ? poolReady
                  ? '已连接 WebDAV 服务端 · 当前暂无已配置的 WebDAV 同步任务。'
                  : '已连接 WebDAV 服务端 · 数据存储池暂未就绪（/nas/pool0）。'
                : '尚未获取到已保存的 WebDAV 同步任务，请刷新重试。'}
            </div>
          ) : null}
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
              <div className="hg-card-btn-pair">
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
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger"
                  disabled={mutationBusy || task.status === 'running'}
                  onClick={() => void handleTaskAction(task.id, 'delete', task.name)}
                  data-testid={`webdav-delete-task-${task.id}`}
                >
                  删除
                </button>
              </div>
            </div>
          ))}
        </div>
      </section>

      {/* Parent Modal: WebDAV Backup Task Modal (§3.3 Nested Modal & Connection Reset Contract) */}
      <HyperGlassModal
        isOpen={taskModalOpen}
        modalId="webdav-parent-task-modal"
        title="新建 WebDAV 备份任务"
        subtitle="配置双向同步方向、远端 WebDAV 连接与两端目录映射"
        size="wide"
        coveredByNestedModal={folderPickerTarget !== null}
        triggerElementId="webdav-open-task-modal-btn"
        backdropTestId="webdav-task-modal-overlay"
        dialogTestId="webdav-task-modal"
        closeAriaLabel="关闭新建任务弹窗"
        closeTestId="webdav-task-modal-close"
        onClose={handleCloseParentTaskModal}
        footer={({ onRequestClose }) => (
          <>
            <button
              type="button"
              className="hg-btn"
              onClick={onRequestClose}
              data-testid="webdav-task-cancel-btn"
            >
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={!canSave || mutationBusy}
              onClick={() => void handleSaveTask()}
              data-testid="webdav-task-save-btn"
            >
              保存任务
            </button>
          </>
        )}
      >
              <div className="hg-workbench-stack" style={{ gap: 14 }}>
                <div>
                  <label className="hg-field-label" htmlFor="webdav-task-name-input">
                    任务名称
                  </label>
                  <input
                    id="webdav-task-name-input"
                    type="text"
                    className="hg-input"
                    value={formState.name}
                    onChange={(e) =>
                      setFormState((prev) => ({ ...prev, name: e.target.value }))
                    }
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
                    value={formState.direction}
                    onChange={(nextId) =>
                      setFormState((prev) =>
                        setWebdavDirection(prev, nextId as WebdavDirection),
                      )
                    }
                    options={[
                      {
                        id: 'upload',
                        label: 'NAS → 远程 · 上传',
                        testId: 'webdav-direction-upload',
                      },
                      {
                        id: 'download',
                        label: '远程 → NAS · 下载',
                        testId: 'webdav-direction-download',
                      },
                    ]}
                  />
                </div>

                {/* Category III AdaptivePicker: Remote Connection (Name + Full URL) */}
                {availableConnections.length === 0 ? (
                  <div
                    className="hg-modal-info-box"
                    data-testid="webdav-live-no-connections-notice"
                  >
                    {settingsLoaded
                      ? '当前暂无已配置的远程 WebDAV 连接节点，请先在主页面添加远程连接。'
                      : '尚未获取到已配置的远程 WebDAV 连接节点，请刷新重试。'}
                  </div>
                ) : null}
                <AdaptivePicker
                  label="远程连接"
                  sheetTitle="选择远程 WebDAV 连接"
                  variant="dual-line"
                  options={connectionPickerOptions}
                  value={formState.connectionId}
                  onChange={(nextConnId) =>
                    setFormState((prev) =>
                      setWebdavConnection(prev, nextConnId, availableConnections),
                    )
                  }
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
                      data-testid="webdav-nas-path-input"
                    />
                    <button
                      id="webdav-select-nas-dir-btn"
                      type="button"
                      className="hg-btn"
                      onClick={() => {
                        setFolderPickerTarget('nas');
                        if (executionMode === 'live') {
                          void handleBrowseDirectories('nas');
                        }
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
                    远程目录 ({activeConnection ? activeConnection.name : '待连接远程节点'})
                  </label>
                  <div className="hg-folder-new-row">
                    <input
                      id="webdav-remote-path-input"
                      type="text"
                      readOnly={executionMode === 'demo'}
                      className="hg-input hg-tabular-nums"
                      value={formState.remotePath}
                      onChange={(e) =>
                        executionMode === 'live'
                          ? setFormState((prev) => ({ ...prev, remotePath: e.target.value }))
                          : undefined
                      }
                      placeholder={formState.remotePlaceholder}
                      data-testid="webdav-remote-path-input"
                    />
                    <button
                      id="webdav-select-remote-dir-btn"
                      type="button"
                      className="hg-btn"
                      disabled={!activeConnection}
                      onClick={() => {
                        if (activeConnection) {
                          setFolderPickerTarget('remote');
                          if (executionMode === 'live') {
                            void handleBrowseDirectories('remote', '/');
                          }
                        }
                      }}
                      data-testid="webdav-select-remote-dir-btn"
                    >
                      选择目录…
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
                <div className="hg-route-summary-box" data-testid="webdav-route-summary">
                  <div className="hg-route-summary-row">
                    <span style={{ color: 'var(--text-muted)' }}>同步方向</span>
                    <strong data-testid="webdav-summary-direction">
                      {routeSummary.directionLabel}
                    </strong>
                  </div>
                  <div className="hg-route-summary-row hg-tabular-nums">
                    <span style={{ color: 'var(--text-muted)' }}>来源 (Source)</span>
                    <strong data-testid="webdav-summary-source">{routeSummary.source}</strong>
                  </div>
                  <div className="hg-route-summary-row hg-tabular-nums">
                    <span style={{ color: 'var(--text-muted)' }}>目的地 (Destination)</span>
                    <strong data-testid="webdav-summary-destination">
                      {routeSummary.destination}
                    </strong>
                  </div>
                </div>
              </div>
      </HyperGlassModal>

      {/* Remote WebDAV Connection Modal */}
      <HyperGlassModal
        isOpen={connModalOpen}
        modalId="webdav-connection-modal"
        title={editingConn ? '编辑远程 WebDAV 连接' : '添加远程 WebDAV 连接'}
        subtitle="仅允许安全公网/局域网 HTTPS/HTTP 节点，凭据以受限权限（0600）保存在本机受保护状态文件"
        triggerElementId={
          editingConn ? `webdav-edit-conn-${editingConn.id}` : 'webdav-open-conn-modal-btn'
        }
        closeDisabled={mutationBusy}
        backdropTestId="webdav-conn-modal-overlay"
        dialogTestId="webdav-conn-modal"
        closeAriaLabel={editingConn ? '关闭编辑连接弹窗' : '关闭添加连接弹窗'}
        onClose={handleCloseConnModal}
        footer={({ onRequestClose }) => (
          <>
            <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              disabled={!connNameInput.trim() || !connUrlInput.trim() || mutationBusy}
              onClick={() => void handleSaveConnection()}
              data-testid="webdav-conn-save-btn"
            >
              {mutationBusy ? '正在保存…' : editingConn ? '保存修改' : '保存连接'}
            </button>
          </>
        )}
      >
              <div className="hg-workbench-stack" style={{ gap: 12 }}>
                {connModalError ? (
                  <div
                    className="hg-modal-danger-box"
                    role="alert"
                    data-testid="webdav-conn-modal-error"
                  >
                    {connModalError}
                  </div>
                ) : null}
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
                    onChange={(e) => {
                      setConnNameInput(e.target.value);
                      if (connModalError) {
                        setConnModalError(null);
                      }
                    }}
                  />
                </div>
                <div>
                  <label className="hg-field-label" htmlFor="webdav-conn-url-input">
                    WebDAV 服务地址
                  </label>
                  <input
                    id="webdav-conn-url-input"
                    type="url"
                    className="hg-input hg-tabular-nums"
                    placeholder="https://dav.example.com/webdav"
                    value={connUrlInput}
                    disabled={mutationBusy}
                    onChange={(e) => {
                      setConnUrlInput(e.target.value);
                      if (connModalError) {
                        setConnModalError(null);
                      }
                    }}
                  />
                </div>
                <div>
                  <label className="hg-field-label" htmlFor="webdav-conn-user-input">
                    用户名（可选）
                  </label>
                  <input
                    id="webdav-conn-user-input"
                    type="text"
                    className="hg-input"
                    value={connUserInput}
                    disabled={mutationBusy}
                    onChange={(e) => {
                      setConnUserInput(e.target.value);
                      if (connModalError) {
                        setConnModalError(null);
                      }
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
                    onChange={(e) => {
                      setConnPassInput(e.target.value);
                      if (connModalError) {
                        setConnModalError(null);
                      }
                    }}
                  />
                  <div
                    className={`hg-field-hint${
                      editPasswordPolicy.requiresPasswordReentry ? ' is-warn' : ''
                    }`}
                    data-testid="webdav-conn-password-hint"
                  >
                    {editPasswordPolicy.hintText}
                  </div>
                </div>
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
              : executionMode === 'demo'
                ? (activeConnection?.directories ?? EMPTY_NAS_DIRECTORIES)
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
          executionMode={executionMode}
          loadingDirectories={loadingDirectories}
          loadError={dirLoadError}
          onBrowseDirectory={
            executionMode === 'live'
              ? (dir) => void handleBrowseDirectories(folderPickerTarget, dir)
              : undefined
          }
          onCreateSubfolder={executionMode === 'live' ? handleCreateSubfolder : undefined}
          onCancel={() => setFolderPickerTarget(null)}
          onConfirm={(selectedPath) => {
            const target = folderPickerTarget;
            setFolderPickerTarget(null);
            setFormState((prev) => setWebdavDirectoryPath(prev, target, selectedPath));
          }}
        />
      ) : null}
    </div>
  );
};
