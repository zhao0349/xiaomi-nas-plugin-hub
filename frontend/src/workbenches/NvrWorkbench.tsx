import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { FolderBrowserModal, type FolderCreateSubfolderResponse } from '../components/FolderBrowserModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { HyperGlassModal } from '../components/HyperGlassModal';
import { SegmentedControl } from '../components/SegmentedControl';
import {
  DEFAULT_NAS_DIRECTORIES,
  EMPTY_NAS_DIRECTORIES,
  mergeDirectoryOptions,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';
import { NvrMediaSessionManager } from '../lib/nvrSession';
import {
  createDemoNvrState,
  formatStreamProbeSummary,
  type NvrCameraDraft,
  type NvrCameraItem,
  type NvrCameraProbed,
  type NvrEngineState,
  type NvrStatePayload,
  type NvrStorageState,
  type NvrWorkbenchTab,
} from '../lib/nvrState';
import {
  type WorkbenchRuntimeContext,
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../lib/workbenchClient';
import { NvrCameraModal } from './nvr/NvrCameraModal';
import { NvrRecordingRules } from './nvr/NvrRecordingRules';
import { NvrRecordingModePicker } from './nvr/NvrRecordingMode';
import { NvrLiveView } from './nvr/NvrLiveView';
import { NvrPlaybackView } from './nvr/NvrPlaybackView';
import { NvrRecordingsView } from './nvr/NvrRecordingsView';
import { MissingCleanupNotice, useMissingCleanup } from './nvr/NvrMissingCleanup';
import { NvrStorageEngineView } from './nvr/NvrStorageEngineView';

export interface NvrWorkbenchProps {
  executionMode?: WorkbenchExecutionMode;
}

const DEMO_STORAGE_KEY = 'nvr.demo.storage-config';

const EMPTY_LIVE_STATE: NvrStatePayload = {
  engine: {
    status: 'stopped',
    pid: null,
    uptimeSec: 0,
    version: '',
    rssBytes: null,
    cpuPercent: null,
    lastError: '',
    poolReady: false,
    storageConfigured: false,
    recordingCount: null,
    activeCameraCount: 0,
  },
  storage: {
    recordingDir: '',
    poolRoot: '',
    poolReady: false,
    poolTotalBytes: null,
    poolFreeBytes: null,
    recordingsBytes: null,
    retentionDays: 30,
    diskThresholdPercent: 85,
    diskThresholdNotice: '录像超过保留天数或数据池达到使用阈值时，引擎会清理专用录像库内的录像。',
  },
  cameras: [],
  capabilities: {
    hasFfmpeg: false,
    ffmpegVersion: null,
    mediaBasePath: '',
    downloadBridge: {
      androidNormalDownload: true,
      windowsMicroApp: true,
      browserHttp: true,
    },
    officialIpcNotice: '仅管理机主添加的 RTSP 摄像机，米家摄像机由原厂应用管理。',
  },
};

export const NvrWorkbench: React.FC<NvrWorkbenchProps> = ({ executionMode = 'live' }) => {
  const runtimeCtx = useMemo(
    () => (executionMode === 'live' ? resolveWorkbenchRuntimeContext('nvr') : null),
    [executionMode],
  );

  const sessionMgrRef = useRef<NvrMediaSessionManager | null>(null);
  if (!sessionMgrRef.current) {
    sessionMgrRef.current = new NvrMediaSessionManager();
  }

  const [liveState, setLiveState] = useState<NvrStatePayload>(EMPTY_LIVE_STATE);
  const [demoState, setDemoState] = useState<NvrStatePayload>(() => {
    const initial = createDemoNvrState();
    if (executionMode === 'demo') {
      try {
        const saved = localStorage.getItem(DEMO_STORAGE_KEY);
        if (saved) {
          initial.storage = { ...initial.storage, ...JSON.parse(saved) };
          initial.deviceTimeZone = initial.storage.deviceTimeZone;
        }
      } catch { /* Use the demo defaults if browser storage is unavailable. */ }
    }
    return initial;
  });
  const state = useMemo(() => {
    if (executionMode !== 'demo') return liveState;
    const time = new Intl.DateTimeFormat('en-GB', { timeZone: demoState.deviceTimeZone || undefined,
      weekday: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).formatToParts(new Date());
    const parts = Object.fromEntries(time.map(part => [part.type, part.value]));
    const today = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].indexOf(parts.weekday) + 1;
    const clock = parts.hour + ':' + parts.minute;
    return { ...demoState, cameras: demoState.cameras.map(camera => {
      const rules = camera.recordingRules;
      const active = demoState.engine.status === 'running' && camera.enabled && camera.online && camera.recordingEnabled &&
        (!rules?.length || rules.some(rule => rule.weekdays.includes(today) && rule.start <= clock && clock < rule.end));
      const motion = camera.recordingMode === 'motion';
      return { ...camera, recording: active && !motion, motionListening: active && motion };
    }) };
  }, [executionMode, demoState, liveState]);

  const [loadingState, setLoadingState] = useState<boolean>(executionMode === 'live');
  const [stateError, setStateError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<NvrWorkbenchTab>('live');
  const missingCleanup = useMissingCleanup(runtimeCtx, executionMode === 'demo');
  const refreshCleanup = missingCleanup.refresh;

  // Camera CRUD modals & actions
  const [cameraModalOpen, setCameraModalOpen] = useState<boolean>(false);
  const [editingCamera, setEditingCamera] = useState<NvrCameraItem | null>(null);
  const [deletingCamera, setDeletingCamera] = useState<NvrCameraItem | null>(null);
  const [cameraBusyId, setCameraBusyId] = useState<string | null>(null);
  const [cameraNotice, setCameraNotice] = useState<{ tone: 'ok' | 'error'; text: string } | null>(null);

  // Storage directory picker
  const [selectedRecordingDir, setSelectedRecordingDir] = useState<string>(
    () => state.storage.recordingDir || '',
  );
  const [folderModalOpen, setFolderModalOpen] = useState<boolean>(false);
  const [directories, setDirectories] = useState<string[]>(() =>
    executionMode === 'demo' ? [...DEFAULT_NAS_DIRECTORIES] : [...EMPTY_NAS_DIRECTORIES],
  );
  const [loadingDirs, setLoadingDirs] = useState<boolean>(false);
  const [dirError, setDirError] = useState<string | null>(null);

  const stateRequestRef = useRef<{ ctx: WorkbenchRuntimeContext; request: AbortController; promise: Promise<void> } | null>(null);
  const updateCamera = (updated: NvrCameraItem) => {
    if (executionMode === 'live') stateRequestRef.current?.request.abort();
    const update = executionMode === 'demo' ? setDemoState : setLiveState;
    update(prev => ({ ...prev, cameras: prev.cameras.map(item => item.id === updated.id ? updated : item) }));
  };
  const fetchState = useCallback(async () => {
    if (executionMode !== 'live' || !runtimeCtx) {
      setLoadingState(false);
      if (executionMode === 'live') setStateError('未获取到 NVR 工作台上下文，请重新打开插件');
      return;
    }
    const pending = stateRequestRef.current;
    if (pending?.ctx === runtimeCtx && !pending.request.signal.aborted) return pending.promise;
    pending?.request.abort();
    const request = new AbortController();
    const promise = (async () => {
      const res = await workbenchApiGet<NvrStatePayload>(runtimeCtx, '/api/state', {
        timeoutMs: 10000, signal: request.signal,
      });
      if (request.signal.aborted) return;
      setLoadingState(false);
      if (!res.ok || !res.data) {
        setStateError(res.error || '未能加载 NVR 录像状态');
        return;
      }
      setStateError(null);
      setLiveState(res.data);
    })().finally(() => {
      if (stateRequestRef.current?.request === request) stateRequestRef.current = null;
    });
    stateRequestRef.current = { ctx: runtimeCtx, request, promise };
    return promise;
  }, [executionMode, runtimeCtx]);

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      if (typeof document === 'undefined' || document.visibilityState !== 'hidden') {
        await Promise.all([fetchState(), refreshCleanup()]);
      }
      if (!cancelled) timer = setTimeout(() => void poll(), 8000);
    };
    void poll();
    return () => {
      cancelled = true;
      clearTimeout(timer);
      stateRequestRef.current?.request.abort();
    };
  }, [fetchState, refreshCleanup]);

  useEffect(() => {
    if (state.storage.recordingDir) {
      setSelectedRecordingDir(state.storage.recordingDir);
    }
  }, [state.storage.recordingDir]);

  const ensureMediaSession = useCallback(
    async (force = false): Promise<boolean> => {
      if (executionMode === 'demo') {
        return true;
      }
      if (!runtimeCtx || !sessionMgrRef.current) {
        return false;
      }
      const res = await sessionMgrRef.current.ensureSession(runtimeCtx, force);
      return res.ok;
    },
    [executionMode, runtimeCtx],
  );

  // Periodic background renewal while media session is active
  useEffect(() => {
    if (executionMode !== 'live' || !runtimeCtx) {
      return undefined;
    }
    const renew = () => {
      const mgr = sessionMgrRef.current;
      if (mgr?.currentSession && (typeof document === 'undefined' || document.visibilityState !== 'hidden')) {
        void mgr.ensureSession(runtimeCtx, false);
      }
    };
    const timer = setInterval(renew, 30_000);
    window.addEventListener('online', renew);
    window.addEventListener('pageshow', renew);
    document.addEventListener('visibilitychange', renew);
    return () => {
      clearInterval(timer);
      window.removeEventListener('online', renew);
      window.removeEventListener('pageshow', renew);
      document.removeEventListener('visibilitychange', renew);
    };
  }, [executionMode, runtimeCtx]);

  const handleBrowseDirectories = async (parentPath?: string) => {
    if (executionMode !== 'live' || !runtimeCtx) {
      return;
    }
    setLoadingDirs(true);
    setDirError(null);
    try {
      const qs = parentPath ? `?parent=${encodeURIComponent(parentPath)}` : '';
      const res = await workbenchApiGet<{ directories?: string[] }>(
        runtimeCtx,
        `/api/storage/dirs${qs}`,
        { timeoutMs: 8000 },
      );
      if (!res.ok || !res.data) {
        setDirError(res.error || '读取 NAS 存储池目录失败');
        return;
      }
      const next = Array.isArray(res.data.directories) ? res.data.directories : [];
      setDirectories((prev) => mergeDirectoryOptions(prev, next));
    } finally {
      setLoadingDirs(false);
    }
  };

  const handleCreateSubfolder = async (
    parentPath: string,
    name: string,
  ): Promise<FolderCreateSubfolderResponse> => {
    if (executionMode === 'demo') {
      const created = `${parentPath.replace(/\/+$/, '')}/${name.trim()}`;
      setDirectories((prev) => mergeDirectoryOptions(prev, [created]));
      return { ok: true, path: created };
    }
    if (!runtimeCtx) {
      return { ok: false, error: '未获取到 NVR 服务上下文' };
    }
    const res = await workbenchApiPost<{ path?: string; directories?: string[] }>(
      runtimeCtx,
      '/api/storage/dirs',
      { parent: parentPath, name },
      { timeoutMs: 8000 },
    );
    if (!res.ok || !res.data?.path) {
      return { ok: false, error: res.error || '创建目录失败' };
    }
    const list = Array.isArray(res.data.directories) ? res.data.directories : [];
    setDirectories((prev) => mergeDirectoryOptions(prev, [res.data!.path!, ...list]));
    return { ok: true, path: res.data.path, directories: list };
  };

  const handleToggleCamera = async (
    cam: NvrCameraItem,
    patch: { recordingEnabled?: boolean; audioEnabled?: boolean },
  ) => {
    setCameraNotice(null);
    if (executionMode === 'demo') {
      setDemoState((prev) => ({
        ...prev,
        cameras: prev.cameras.map((item) =>
          item.id === cam.id
            ? {
                ...item,
                ...patch,
                recording: prev.engine.status === 'running' && item.online && item.enabled &&
                  (patch.recordingEnabled ?? item.recordingEnabled),
              }
            : item,
        ),
      }));
      return;
    }
    if (!runtimeCtx) return;
    setCameraBusyId(cam.id);
    try {
      const res = await workbenchApiPost<{ camera?: NvrCameraItem }>(
        runtimeCtx,
        '/api/cameras/toggle',
        { id: cam.id, ...patch },
        { timeoutMs: 60_000 },
      );
      if (!res.ok || !res.data?.camera) {
        setCameraNotice({ tone: 'error', text: res.error || '切换摄像机设置失败' });
        return;
      }
      setLiveState((prev) => ({
        ...prev,
        cameras: prev.cameras.map((item) =>
          item.id === cam.id ? res.data!.camera! : item,
        ),
      }));
    } finally {
      setCameraBusyId(null);
    }
  };

  const handleReprobeCamera = async (cam: NvrCameraItem) => {
    setCameraNotice(null);
    if (executionMode === 'demo') {
      setCameraNotice({ tone: 'ok', text: `演示沙箱：已刷新 ${cam.name} 码流探测信息` });
      return;
    }
    if (!runtimeCtx) return;
    setCameraBusyId(cam.id);
    try {
      const res = await workbenchApiPost<{ camera?: NvrCameraItem }>(
        runtimeCtx,
        '/api/cameras/reprobe',
        { id: cam.id },
        { timeoutMs: 60_000 },
      );
      if (!res.ok || !res.data?.camera) {
        setCameraNotice({ tone: 'error', text: res.error || '重新探测码流失败' });
        return;
      }
      setLiveState((prev) => ({
        ...prev,
        cameras: prev.cameras.map((item) =>
          item.id === cam.id ? res.data!.camera! : item,
        ),
      }));
      setCameraNotice({ tone: 'ok', text: `已完成「${cam.name}」的码流重新探测` });
    } finally {
      setCameraBusyId(null);
    }
  };

  const handleConfirmDeleteCamera = async () => {
    const cam = deletingCamera;
    if (!cam) return;
    setDeletingCamera(null);
    setCameraNotice(null);
    if (executionMode === 'demo') {
      setDemoState((prev) => ({
        ...prev,
        cameras: prev.cameras.filter((c) => c.id !== cam.id),
      }));
      setCameraNotice({ tone: 'ok', text: `演示沙箱：已移除摄像机「${cam.name}」` });
      return;
    }
    if (!runtimeCtx) return;
    setCameraBusyId(cam.id);
    try {
      const res = await workbenchApiPost<{ id?: string }>(
        runtimeCtx,
        '/api/cameras/delete',
        { id: cam.id, confirmDelete: true },
        { timeoutMs: 60_000 },
      );
      if (!res.ok) {
        setCameraNotice({ tone: 'error', text: res.error || '删除摄像机失败' });
        return;
      }
      setLiveState((prev) => ({
        ...prev,
        cameras: prev.cameras.filter((c) => c.id !== cam.id),
      }));
      setCameraNotice({ tone: 'ok', text: `已删除摄像机「${cam.name}」（磁盘已有历史录像文件保留）` });
    } finally {
      setCameraBusyId(null);
    }
  };

  const handleDemoCameraSave = (
    draft: NvrCameraDraft,
    editing: NvrCameraItem | null,
    probed: NvrCameraProbed | null,
  ) => {
    setDemoState((prev) => {
      if (editing) {
        return {
          ...prev,
          cameras: prev.cameras.map((item) =>
            item.id === editing.id
              ? {
                  ...item,
                  name: draft.name.trim(),
                  enabled: draft.enabled,
                  recordingEnabled: draft.recordingEnabled,
                  audioEnabled: draft.audioEnabled,
                  recording: prev.engine.status === 'running' && item.online && draft.enabled && draft.recordingEnabled,
                  probed: probed ?? item.probed,
                }
              : item,
          ),
        };
      }
      const nextCam: NvrCameraItem = {
        id: `cam-demo-${Date.now()}`,
        name: draft.name.trim(),
        enabled: draft.enabled,
        recordingEnabled: draft.recordingEnabled,
        audioEnabled: draft.audioEnabled,
        online: draft.enabled && prev.engine.status === 'running',
        recording: draft.enabled && draft.recordingEnabled && prev.engine.status === 'running',
        mainUrlMasked: draft.mainUrl.trim() || 'rtsp://192.168.31.188:554/***',
        subUrlMasked: draft.subUrl.trim(),
        hasMainCredentials: Boolean(draft.mainUsername.trim()),
        hasSubCredentials: Boolean(draft.subUsername.trim()),
        probed: probed ?? {
          probedAt: null,
          main: {
            available: false,
            videoCodec: null,
            width: null,
            height: null,
            fps: null,
            audioCodec: null,
            audioSampleRate: null,
            audioChannels: null,
            error: null,
          },
          sub: {
            available: false,
            videoCodec: null,
            width: null,
            height: null,
            fps: null,
            audioCodec: null,
            audioSampleRate: null,
            audioChannels: null,
            error: null,
          },
          error: null,
        },
      };
      return { ...prev, cameras: [...prev.cameras, nextCam] };
    });
  };

  const needsStorageGuide = executionMode === 'live' && !state.storage.recordingDir;
  const needsCameraGuide = state.cameras.length === 0;

  return (
    <div className="hg-nvr-workbench" data-testid="nvr-workbench">
      <MissingCleanupNotice cleanup={missingCleanup} />
      {/* Top Toolbar */}
      <div className="hg-wb-toolbar">
        <SegmentedControl
          ariaLabel="摄像头录像工作台导航"
          value={activeTab}
          onChange={(nextId) => setActiveTab(nextId as NvrWorkbenchTab)}
          dataTestId="nvr-nav-tabs"
          options={[
            { id: 'live', label: '实时监控', testId: 'nvr-tab-live' },
            { id: 'playback', label: '历史回放', testId: 'nvr-tab-playback' },
            { id: 'recordings', label: '录像管理', testId: 'nvr-tab-recordings' },
            { id: 'cameras', label: '摄像机', count: state.cameras.length, testId: 'nvr-tab-cameras' },
            { id: 'storage', label: '存储与引擎', testId: 'nvr-tab-storage' },
          ]}
        />
        <div className="hg-wb-actions">
          {executionMode === 'live' ? (
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              onClick={() => void Promise.all([fetchState(), refreshCleanup()])}
              disabled={loadingState}
              data-testid="nvr-refresh-state-btn"
            >
              <HyperGlassIcon name="refresh" size={14} className={loadingState ? 'hg-spin' : ''} />
              <span>{loadingState ? '刷新中…' : '刷新状态'}</span>
            </button>
          ) : null}
          <button
            id="nvr-top-add-camera-btn"
            type="button"
            className="hg-btn hg-btn-sm hg-btn-primary"
            onClick={() => {
              setEditingCamera(null);
              setCameraModalOpen(true);
            }}
            data-testid="nvr-add-camera-btn"
          >
            <HyperGlassIcon name="plus" size={14} />
            <span>添加摄像机</span>
          </button>
        </div>
      </div>

      {stateError ? (
        <div className="hg-nvr-banner is-error" role="alert">
          {stateError}
        </div>
      ) : null}

      {/* Live Monitoring Tab */}
      {activeTab === 'live' ? (
        needsStorageGuide || needsCameraGuide ? (
          <div className="hg-dm-panel hg-nvr-onboarding" data-testid="nvr-onboarding-card">
            <div className="hg-dm-panel-head">
              <div className="hg-dm-panel-title-wrap">
                <span className="hg-dm-section-icon">
                  <HyperGlassIcon name="camera-video" size={20} />
                </span>
                <h3 className="hg-dm-panel-title">初始化 NVR 监控与录像</h3>
              </div>
            </div>
            <p className="hg-field-hint">
              完成以下步骤即可在 NAS 持续录制 RTSP 摄像机，并在各端实时预览与回放。
            </p>
            <div className="hg-wb-grid-2">
              <div className="hg-nvr-guide-step">
                <div className="hg-nvr-guide-step-head">
                  <strong>1. 指定专用录像目录</strong>
                  <span className={`hg-dm-status-pill ${needsStorageGuide ? 'hg-pill-warn' : 'hg-pill-ok'}`}>
                    {needsStorageGuide ? '待配置' : '已就绪'}
                  </span>
                </div>
                <p className="hg-field-hint">
                  为避免误清理日常文件，录像必须保存在 NAS 数据池下的专用空子目录中。
                </p>
                <button
                  type="button"
                  className="hg-btn hg-btn-primary hg-btn-sm"
                  onClick={() => setActiveTab('storage')}
                >
                  前往设置录像目录
                </button>
              </div>
              <div className="hg-nvr-guide-step">
                <div className="hg-nvr-guide-step-head">
                  <strong>2. 添加 RTSP 摄像机</strong>
                  <span className={`hg-dm-status-pill ${needsCameraGuide ? 'hg-pill-warn' : 'hg-pill-ok'}`}>
                    {needsCameraGuide ? '待添加' : `已配置 ${state.cameras.length} 台`}
                  </span>
                </div>
                <p className="hg-field-hint">
                  {state.capabilities.officialIpcNotice}
                </p>
                <button
                  type="button"
                  className="hg-btn hg-btn-primary hg-btn-sm"
                  onClick={() => {
                    setEditingCamera(null);
                    setCameraModalOpen(true);
                  }}
                >
                  添加 RTSP 摄像机
                </button>
              </div>
            </div>
          </div>
        ) : (
          <NvrLiveView
            executionMode={executionMode}
            cameras={state.cameras}
            engineStatus={state.engine.status}
            hasFfmpeg={state.capabilities.hasFfmpeg}
            mediaBasePath={state.capabilities.mediaBasePath}
            runtimeCtx={runtimeCtx}
            ensureMediaSession={ensureMediaSession}
            onNavigateTab={setActiveTab}
          />
        )
      ) : null}

      {/* Historical Playback Tab */}
      {activeTab === 'playback' ? (
        <NvrPlaybackView
          engineStatus={state.engine.status}
          onOpenStorage={() => setActiveTab('storage')}
          onOpenRecordings={() => setActiveTab('recordings')}
          executionMode={executionMode}
          cameras={state.cameras}
          capabilities={state.capabilities}
          runtimeCtx={runtimeCtx}
          ensureMediaSession={ensureMediaSession}
          deviceTimeZone={state.deviceTimeZone}
        />
      ) : null}

      {/* Cameras Management Tab */}
      {activeTab === 'recordings' && (
        <NvrRecordingsView executionMode={executionMode} cameras={state.cameras} missingCleanup={missingCleanup}
          capabilities={state.capabilities} runtimeCtx={runtimeCtx} ensureMediaSession={ensureMediaSession}
          deviceTimeZone={state.deviceTimeZone} />
      )}

      {activeTab === 'cameras' ? (
        <div className="hg-nvr-cameras-root" data-testid="nvr-cameras-view">
          <div className="hg-nvr-notice-box">
            <strong>设备分工说明：</strong>
            <span>{state.capabilities.officialIpcNotice}</span>
          </div>

          {cameraNotice ? (
            <div
              className={`hg-nvr-banner ${cameraNotice.tone === 'error' ? 'is-error' : 'is-ok'}`}
              role={cameraNotice.tone === 'error' ? 'alert' : 'status'}
            >
              {cameraNotice.text}
            </div>
          ) : null}

          {state.cameras.length === 0 ? (
            <div className="hg-dm-panel">
              <p className="hg-field-hint">尚未添加任何 RTSP 摄像机，请点击上方「添加摄像机」。</p>
            </div>
          ) : (
            <div className="hg-nvr-camera-list">
              {state.cameras.map((cam) => {
                const busy = cameraBusyId === cam.id;
                return (
                  <article key={cam.id} className="hg-dm-panel hg-nvr-camera-card">
                    <div className="hg-dm-panel-head">
                      <div className="hg-dm-panel-title-wrap">
                        <span className="hg-dm-section-icon">
                          <HyperGlassIcon name="camera-video" size={18} />
                        </span>
                        <div>
                          <h3 className="hg-dm-panel-title">{cam.name}</h3>
                          <p className="hg-field-hint hg-tabular">主码流：{cam.mainUrlMasked}</p>
                        </div>
                      </div>
                      <span className={`hg-dm-status-pill ${cam.recording || cam.motionListening ? 'hg-pill-ok' : 'hg-pill-neutral'}`}
                        data-testid={'nvr-camera-status-' + cam.id}>
                        {cam.recording ? '录像中' : cam.motionListening ? '监听中' : !cam.enabled ? '已停用' : cam.online ? '在线 · 未录像' : '未连接 · 未录像'}
                      </span>
                    </div>

                    <div className="hg-nvr-probe-details">
                      <div>
                        <strong>主码流：</strong>
                        <span>{formatStreamProbeSummary(cam.probed?.main)}</span>
                      </div>
                      {cam.subUrlMasked ? (
                        <div>
                          <strong>子码流：</strong>
                          <span>{formatStreamProbeSummary(cam.probed?.sub)}</span>
                        </div>
                      ) : null}
                      {cam.probed?.error ? (
                        <p className="hg-field-hint is-warn">探测提示：{cam.probed.error}</p>
                      ) : null}
                    </div>

                    <div className="hg-nvr-camera-card-actions">
                      <div className="hg-nvr-controls-group">
                        <button
                          type="button"
                          className={`hg-btn hg-btn-sm ${cam.recordingEnabled ? 'hg-btn-primary' : ''}`}
                          disabled={busy}
                          aria-pressed={cam.recordingEnabled}
                          onClick={() =>
                            void handleToggleCamera(cam, { recordingEnabled: !cam.recordingEnabled })
                          }
                        >
                          <HyperGlassIcon name="record-dot" size={14} />
                          <span>{cam.recordingEnabled ? '录像已开启' : '录像已关闭'}</span>
                        </button>
                        <button
                          type="button"
                          className={`hg-btn hg-btn-sm ${cam.audioEnabled ? 'hg-btn-primary' : ''}`}
                          disabled={busy}
                          onClick={() =>
                            void handleToggleCamera(cam, { audioEnabled: !cam.audioEnabled })
                          }
                        >
                          <HyperGlassIcon name={cam.audioEnabled ? 'volume-on' : 'volume-off'} size={14} />
                          <span>{cam.audioEnabled ? '音频已开启' : '音频已关闭'}</span>
                        </button>
                        <NvrRecordingRules camera={cam} demo={executionMode === 'demo'} ctx={runtimeCtx} onUpdated={updateCamera} />
                      </div>

                      <div className="nvr-camera-mode-actions">
                        <NvrRecordingModePicker camera={cam} ctx={runtimeCtx} demo={executionMode === 'demo'} disabled={busy} onUpdated={updateCamera} />
                        <div className="hg-nvr-controls-group">
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            disabled={busy}
                            onClick={() => void handleReprobeCamera(cam)}
                          >
                            {busy ? '处理中…' : '重新探测'}
                          </button>
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            disabled={busy}
                            onClick={() => {
                              setEditingCamera(cam);
                              setCameraModalOpen(true);
                            }}
                          >
                            编辑
                          </button>
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            disabled={busy}
                            onClick={() => setDeletingCamera(cam)}
                          >
                            删除
                          </button>
                        </div>
                      </div>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </div>
      ) : null}

      {/* Storage & Engine Tab */}
      {activeTab === 'storage' ? (
        <NvrStorageEngineView
          state={state}
          executionMode={executionMode}
          runtimeCtx={runtimeCtx}
          selectedRecordingDir={selectedRecordingDir}
          onSelectFolderClick={() => {
            setFolderModalOpen(true);
            void handleBrowseDirectories();
          }}
          onStorageSaved={(nextStorage: NvrStorageState) => {
            if (executionMode === 'demo') {
              const { recordingDir, retentionDays, diskThresholdPercent, segmentSeconds, deviceTimeZone } = nextStorage;
              localStorage.setItem(DEMO_STORAGE_KEY, JSON.stringify({ recordingDir, retentionDays, diskThresholdPercent, segmentSeconds, deviceTimeZone }));
            }
            setSelectedRecordingDir(nextStorage.recordingDir);
            const setState = executionMode === 'demo' ? setDemoState : setLiveState;
            setState((prev) => ({
              ...prev,
              deviceTimeZone: nextStorage.deviceTimeZone ?? prev.deviceTimeZone,
              storage: nextStorage,
              engine: { ...prev.engine, storageConfigured: Boolean(nextStorage.recordingDir) },
            }));
          }}
          onEngineUpdated={(nextEngine: NvrEngineState) => {
            setLiveState((prev) => ({ ...prev, engine: nextEngine }));
          }}
          onDemoUpdateState={setDemoState}
        />
      ) : null}

      {/* Add/Edit Camera Modal */}
      <NvrCameraModal
        isOpen={cameraModalOpen}
        editingCamera={editingCamera}
        executionMode={executionMode}
        runtimeCtx={runtimeCtx}
        triggerElementId="nvr-top-add-camera-btn"
        onClose={() => setCameraModalOpen(false)}
        onSaved={(savedCam) => {
          setLiveState((prev) => {
            const exists = prev.cameras.some((c) => c.id === savedCam.id);
            return {
              ...prev,
              cameras: exists
                ? prev.cameras.map((c) => (c.id === savedCam.id ? savedCam : c))
                : [...prev.cameras, savedCam],
            };
          });
          setCameraNotice({ tone: 'ok', text: `已保存摄像机「${savedCam.name}」` });
        }}
        onDemoSave={handleDemoCameraSave}
      />

      {/* Confirm Delete Camera Modal */}
      <HyperGlassModal
        isOpen={Boolean(deletingCamera)}
        modalId="nvr-delete-camera-modal"
        title="确认删除摄像机"
        onClose={() => setDeletingCamera(null)}
        footer={
          <div className="hg-nvr-modal-footer-right">
            <button type="button" className="hg-btn" onClick={() => setDeletingCamera(null)}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => void handleConfirmDeleteCamera()}
              data-testid="nvr-confirm-delete-camera-btn"
            >
              确认删除配置
            </button>
          </div>
        }
      >
        <p className="hg-field-hint">
          确认移除摄像机「{deletingCamera?.name}」？删除后将停止该路推流与继续录像；
          <strong>NAS 磁盘上已保存的历史录像文件不会被删除</strong>。
        </p>
      </HyperGlassModal>

      {/* Folder Browser Modal for NVR专用目录 */}
      {folderModalOpen ? (
        <FolderBrowserModal
          modalId="nvr-storage-folder-modal"
          title="选择专用录像库目录"
          storageLabel="NAS 数据池目录"
          directories={directories}
          initialPath={selectedRecordingDir || state.storage.poolRoot}
          rootPath={state.storage.poolRoot || undefined}
          triggerElementId="nvr-browse-storage-dir-btn"
          executionMode={executionMode}
          loadingDirectories={loadingDirs}
          loadError={dirError}
          onBrowseDirectory={(dir) => handleBrowseDirectories(dir)}
          onCreateSubfolder={(parent, name) => handleCreateSubfolder(parent, name)}
          onCancel={() => setFolderModalOpen(false)}
          onConfirm={(pickedPath) => {
            setSelectedRecordingDir(pickedPath);
            setFolderModalOpen(false);
          }}
        />
      ) : null}
    </div>
  );
};
