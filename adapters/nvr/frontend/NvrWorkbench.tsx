import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ConfirmActionModal, useConfirmAction } from '../../../frontend/src/components/ConfirmActionModal';
import { FolderBrowserModal, type FolderCreateSubfolderResponse } from '../../../frontend/src/components/FolderBrowserModal';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { useToast } from '../../../frontend/src/components/NotificationCenterProvider';
import {
  SegmentedControl,
  SegmentedTabPanel,
  segmentedPanelId,
  segmentedTabId,
} from '../../../frontend/src/components/SegmentedControl';
import { EMPTY_NAS_DIRECTORIES, mergeDirectoryOptions } from '../../../frontend/src/lib/folderBrowserState';
import { NvrMediaSessionManager } from './lib/nvrSession';
import {
  DEFAULT_NVR_ALERTS_CONFIG,
  formatStreamProbeSummary,
  type NvrAlertsConfig,
  type NvrCameraItem,
  type NvrEngineState,
  type NvrLegacyShmState,
  type NvrStatePayload,
  type NvrStorageState,
  type NvrWorkbenchTab,
} from './lib/nvrState';
import {
  type WorkbenchRuntimeContext,
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../../frontend/src/lib/workbenchClient';
import { NvrCameraModal } from './components/NvrCameraModal';
import { NvrRecordingRules } from './components/NvrRecordingRules';
import { NvrRecordingModePicker } from './components/NvrRecordingMode';
import { NvrLiveView } from './components/NvrLiveView';
import { NvrPlaybackView } from './components/NvrPlaybackView';
import { NvrRecordingsView } from './components/NvrRecordingsView';
import { useMissingCleanup } from './components/NvrMissingCleanup';
import { NvrStorageEngineView } from './components/NvrStorageEngineView';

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
    maxArchiveGb: null,
    diskThresholdPercent: 85,
    diskThresholdNotice: '录像超过保留天数或数据池达到使用阈值时，引擎会清理专用录像库内的录像。',
  },
  alerts: DEFAULT_NVR_ALERTS_CONFIG,
  cameras: [],
  capabilities: {
    hasFfmpeg: false,
    ffmpegVersion: null,
    mediaBasePath: '',
    downloadBridge: {
      androidNormalDownload: true,
      windowsMicroApp: true,
      browserHttp: false,
    },
    officialIpcNotice: '仅管理机主添加的 RTSP 摄像机，米家摄像机由原厂应用管理。',
  },
};

export const NvrWorkbench: React.FC = () => {
  const runtimeCtx = useMemo(() => resolveWorkbenchRuntimeContext('nvr'), []);

  const sessionMgrRef = useRef<NvrMediaSessionManager | null>(null);
  if (!sessionMgrRef.current) {
    sessionMgrRef.current = new NvrMediaSessionManager();
  }

  const [state, setState] = useState<NvrStatePayload>(EMPTY_LIVE_STATE);
  const [loadingState, setLoadingState] = useState<boolean>(true);
  const [stateError, setStateError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<NvrWorkbenchTab>('live');
  const missingCleanup = useMissingCleanup(runtimeCtx);
  const refreshCleanup = missingCleanup.refresh;

  // Camera CRUD modals & actions
  const confirmAction = useConfirmAction();
  const [cameraModalOpen, setCameraModalOpen] = useState<boolean>(false);
  const [editingCamera, setEditingCamera] = useState<NvrCameraItem | null>(null);
  const [cameraBusy, setCameraBusy] = useState<{
    id: string;
    action: 'recording' | 'audio' | 'reprobe' | 'delete';
  } | null>(null);
  const [cameraError, setCameraError] = useState<string | null>(null);
  const toast = useToast();
  const cameraModalTriggerRef = useRef<HTMLElement | null>(null);
  const deleteCameraTriggerRef = useRef<HTMLElement | null>(null);

  // Storage directory picker
  const [selectedRecordingDir, setSelectedRecordingDir] = useState<string>(
    () => state.storage.recordingDir || '',
  );
  const [folderModalOpen, setFolderModalOpen] = useState<boolean>(false);
  const [directories, setDirectories] = useState<string[]>(() => [...EMPTY_NAS_DIRECTORIES]);
  const [loadingDirs, setLoadingDirs] = useState<boolean>(false);
  const [dirError, setDirError] = useState<string | null>(null);
  const [clearingLegacyShm, setClearingLegacyShm] = useState<boolean>(false);
  const [legacyShmError, setLegacyShmError] = useState<string | null>(null);

  const stateRequestRef = useRef<{ ctx: WorkbenchRuntimeContext; request: AbortController; promise: Promise<void> } | null>(null);
  const applyStateMutation = (mutate: (previous: NvrStatePayload) => NvrStatePayload) => {
    stateRequestRef.current?.request.abort();
    setState(mutate);
  };
  const updateCamera = (updated: NvrCameraItem) => {
    applyStateMutation(prev => ({ ...prev, cameras: prev.cameras.map(item => item.id === updated.id ? updated : item) }));
  };
  const fetchState = useCallback(async () => {
    if (!runtimeCtx) {
      setLoadingState(false);
      setStateError('未获取到 NVR 工作台上下文，请重新打开插件');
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
      setState(res.data);
    })().finally(() => {
      if (stateRequestRef.current?.request === request) stateRequestRef.current = null;
    });
    stateRequestRef.current = { ctx: runtimeCtx, request, promise };
    return promise;
  }, [runtimeCtx]);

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
      if (!runtimeCtx || !sessionMgrRef.current) {
        return false;
      }
      const res = await sessionMgrRef.current.ensureSession(runtimeCtx, force);
      return res.ok;
    },
    [runtimeCtx],
  );

  // Periodic background renewal while media session is active
  useEffect(() => {
    if (!runtimeCtx) {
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
  }, [runtimeCtx]);

  const handleBrowseDirectories = async (parentPath?: string) => {
    if (!runtimeCtx) {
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
    if (!runtimeCtx) return;
    setCameraError(null);
    setCameraBusy({ id: cam.id, action: patch.recordingEnabled !== undefined ? 'recording' : 'audio' });
    try {
      const res = await workbenchApiPost<{ camera?: NvrCameraItem }>(
        runtimeCtx,
        '/api/cameras/toggle',
        { id: cam.id, ...patch },
        { timeoutMs: 60_000 },
      );
      if (!res.ok || !res.data?.camera) {
        setCameraError(res.error || '切换摄像机设置失败');
        return;
      }
      updateCamera(res.data.camera);
    } finally {
      setCameraBusy(null);
    }
  };

  const handleReprobeCamera = async (cam: NvrCameraItem) => {
    if (!runtimeCtx) return;
    setCameraError(null);
    setCameraBusy({ id: cam.id, action: 'reprobe' });
    try {
      const res = await workbenchApiPost<{ camera?: NvrCameraItem }>(
        runtimeCtx,
        '/api/cameras/reprobe',
        { id: cam.id },
        { timeoutMs: 60_000 },
      );
      if (!res.ok || !res.data?.camera) {
        setCameraError(res.error || '重新探测码流失败');
        return;
      }
      updateCamera(res.data.camera);
      toast(`已完成「${cam.name}」的码流重新探测`);
    } finally {
      setCameraBusy(null);
    }
  };

  const handleConfirmDeleteCamera = async (cam: NvrCameraItem) => {
    if (!runtimeCtx) return;
    setCameraError(null);
    setCameraBusy({ id: cam.id, action: 'delete' });
    try {
      const res = await workbenchApiPost<{ id?: string }>(
        runtimeCtx,
        '/api/cameras/delete',
        { id: cam.id, confirmDelete: true },
        { timeoutMs: 60_000 },
      );
      if (!res.ok) {
        const errMsg = res.error?.trim() || '删除摄像机失败';
        setCameraError(errMsg);
        return { ok: false, error: errMsg };
      }
      applyStateMutation((prev) => ({
        ...prev,
        cameras: prev.cameras.filter((c) => c.id !== cam.id),
      }));
      toast(`已删除摄像机「${cam.name}」（磁盘已有历史录像文件保留）`);
    } finally {
      setCameraBusy(null);
    }
  };

  const handleClearLegacyShm = async () => {
    if (!runtimeCtx || clearingLegacyShm) return;
    setClearingLegacyShm(true);
    setLegacyShmError(null);
    try {
      const res = await workbenchApiPost<{ cleared?: number; legacyShm?: NvrLegacyShmState }>(
        runtimeCtx,
        '/api/storage/legacy-shm/clear',
        {},
        { timeoutMs: 10_000 },
      );
      if (!res.ok || !res.data) {
        setLegacyShmError(res.error || '清理旧版索引残留失败，请稍后重试');
        return;
      }
      applyStateMutation((prev) => ({
        ...prev,
        legacyShm: res.data!.legacyShm ?? { count: 0, files: [] },
      }));
    } catch (err) {
      setLegacyShmError(err instanceof Error ? err.message : '清理旧版索引残留失败，请稍后重试');
    } finally {
      setClearingLegacyShm(false);
    }
  };

  const needsStorageGuide = !state.storage.recordingDir;
  const needsCameraGuide = state.cameras.length === 0;
  const legacyShmCount = state.legacyShm?.count ?? 0;

  return (
    <div className="hg-nvr-workbench" data-testid="nvr-workbench">
      {legacyShmCount > 0 ? (
        <div className="hg-nvr-banner is-warn" role="status" data-testid="nvr-legacy-shm-banner">
          <span>
            检测到 {legacyShmCount} 个旧版本遗留的索引共享内存残留文件（不再被当前版本使用），可一键清理。
          </span>
          <div className="hg-nvr-banner-actions">
            <button
              type="button"
              className="hg-btn hg-btn-sm hg-btn-primary"
              disabled={clearingLegacyShm}
              data-testid="nvr-legacy-shm-clear"
              onClick={() => void handleClearLegacyShm()}
            >
              {clearingLegacyShm ? '清理中…' : '一键清理残留'}
            </button>
          </div>
        </div>
      ) : null}
      {legacyShmError ? (
        <div className="hg-nvr-banner is-error" role="alert">
          {legacyShmError}
        </div>
      ) : null}
      {/* Top Toolbar */}
      <div className="hg-wb-toolbar">
        <SegmentedControl
          role="tablist"
          idPrefix="nvr-workbench"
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
          <button
            id="nvr-top-add-camera-btn"
            type="button"
            className="hg-btn hg-btn-sm hg-btn-primary"
            onClick={(e) => {
              cameraModalTriggerRef.current = e.currentTarget;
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
      <SegmentedTabPanel idPrefix="nvr-workbench" optionId="live" hidden={activeTab !== 'live'}>
        {activeTab === 'live' ? (
          needsStorageGuide || needsCameraGuide ? (
          <div className="hg-dm-panel hg-nvr-onboarding" data-testid="nvr-onboarding-card">
            <div className="hg-dm-panel-head">
              <div className="hg-dm-panel-title-wrap">
                <span className="hg-dm-section-icon">
                  <HyperGlassIcon name="camera-video" size={20} />
                </span>
                <h2 className="hg-dm-panel-title">初始化 NVR 监控与录像</h2>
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
                  onClick={(e) => {
                    cameraModalTriggerRef.current = e.currentTarget;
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
            cameras={state.cameras}
            engineStatus={state.engine.status}
            hasFfmpeg={state.capabilities.hasFfmpeg}
            mediaBasePath={state.capabilities.mediaBasePath}
            downloadBridge={state.capabilities.downloadBridge}
            runtimeCtx={runtimeCtx}
            ensureMediaSession={ensureMediaSession}
            onNavigateTab={setActiveTab}
          />
          )
        ) : null}
      </SegmentedTabPanel>

      {/* Historical Playback Tab */}
      <SegmentedTabPanel idPrefix="nvr-workbench" optionId="playback" hidden={activeTab !== 'playback'}>
        {activeTab === 'playback' ? (
          <NvrPlaybackView
            engineStatus={state.engine.status}
            onOpenStorage={() => setActiveTab('storage')}
            onOpenRecordings={() => setActiveTab('recordings')}
            cameras={state.cameras}
            capabilities={state.capabilities}
            runtimeCtx={runtimeCtx}
            ensureMediaSession={ensureMediaSession}
            deviceTimeZone={state.deviceTimeZone}
          />
        ) : null}
      </SegmentedTabPanel>

      {/* Cameras Management Tab */}
      <SegmentedTabPanel idPrefix="nvr-workbench" optionId="recordings" hidden={activeTab !== 'recordings'}>
        {activeTab === 'recordings' ? (
          <NvrRecordingsView cameras={state.cameras} missingCleanup={missingCleanup}
            capabilities={state.capabilities} runtimeCtx={runtimeCtx} ensureMediaSession={ensureMediaSession}
            deviceTimeZone={state.deviceTimeZone} />
        ) : null}
      </SegmentedTabPanel>

      <div
        className="hg-nvr-cameras-root"
        role="tabpanel"
        id={segmentedPanelId('nvr-workbench', 'cameras')}
        aria-labelledby={segmentedTabId('nvr-workbench', 'cameras')}
        hidden={activeTab !== 'cameras'}
        data-testid={activeTab === 'cameras' ? 'nvr-cameras-view' : undefined}
      >
        {activeTab === 'cameras' ? (
          <>
          <div className="hg-nvr-notice-box">
            <strong>设备分工说明：</strong>
            <span>{state.capabilities.officialIpcNotice}</span>
          </div>
          {cameraError && !confirmAction.isOpen ? (
            <div className="hg-nvr-banner is-error" role="alert">
              {cameraError}
            </div>
          ) : null}

          {state.cameras.length === 0 ? (
            <div className="hg-dm-panel">
              <p className="hg-field-hint">尚未添加任何 RTSP 摄像机，请点击上方「添加摄像机」。</p>
            </div>
          ) : (
            <div className="hg-nvr-camera-list">
              {state.cameras.map((cam) => {
                const busy = cameraBusy?.id === cam.id;
                const reprobeBusy = busy && cameraBusy?.action === 'reprobe';
                return (
                  <article key={cam.id} className="hg-dm-panel hg-nvr-camera-card">
                    <div className="hg-dm-panel-head">
                      <div className="hg-dm-panel-title-wrap">
                        <span className="hg-dm-section-icon">
                          <HyperGlassIcon name="camera-video" size={18} />
                        </span>
                        <div>
                          <h2 className="hg-dm-panel-title">{cam.name}</h2>
                          <p className="hg-field-hint hg-tabular-nums">主码流：{cam.mainUrlMasked}</p>
                        </div>
                      </div>
                      <span className={`hg-dm-status-pill ${cam.recording || cam.motionListening ? 'hg-pill-ok' : 'hg-pill-neutral'}`}
                        data-testid={'nvr-camera-status-' + cam.id}>
                        {cam.recording ? '录像中' : cam.motionListening ? '监听中' : !cam.enabled ? '已停用' : cam.online ? '在线 · 未录像' : '未连接 · 未录像'}
                      </span>
                    </div>

                    <div className="nvr-camera-layout">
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
                        {typeof cam.retentionDays === 'number' && cam.retentionDays >= 1 ? (
                          <div data-testid={`nvr-camera-retention-${cam.id}`}>
                            <strong>保留周期：</strong>
                            <span>独立保留 {cam.retentionDays} 天（覆盖全局 {state.storage.retentionDays} 天）</span>
                          </div>
                        ) : null}
                        {cam.probed?.error ? (
                          <p className="hg-field-hint is-warn">探测提示：{cam.probed.error}</p>
                        ) : null}
                      </div>
                      <div className="hg-nvr-controls-group nvr-camera-recording-controls">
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
                          aria-pressed={cam.audioEnabled}
                          onClick={() =>
                            void handleToggleCamera(cam, { audioEnabled: !cam.audioEnabled })
                          }
                        >
                          <HyperGlassIcon name={cam.audioEnabled ? 'volume-on' : 'volume-off'} size={14} />
                          <span>{cam.audioEnabled ? '音频已开启' : '音频已关闭'}</span>
                        </button>
                        <NvrRecordingRules camera={cam} ctx={runtimeCtx} onUpdated={updateCamera} />
                      </div>

                      <NvrRecordingModePicker camera={cam} ctx={runtimeCtx} disabled={busy} onUpdated={updateCamera} />
                      <div className="hg-nvr-controls-group nvr-camera-management-controls">
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={busy}
                          onClick={() => void handleReprobeCamera(cam)}
                        >
                          {reprobeBusy ? '探测中…' : '重新探测'}
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          disabled={busy}
                          onClick={(e) => {
                            cameraModalTriggerRef.current = e.currentTarget;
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
                          onClick={(e) => {
                            deleteCameraTriggerRef.current = e.currentTarget;
                            confirmAction.requestConfirm({
                              modalId: 'nvr-delete-camera-modal',
                              title: '确认删除摄像机',
                              message: (
                                <>
                                  确认移除摄像机「{cam.name}」？删除后将停止该路推流与继续录像；
                                  <strong>NAS 磁盘上已保存的历史录像文件不会被删除</strong>。
                                </>
                              ),
                              confirmLabel: '确认删除配置',
                              busyLabel: '正在删除…',
                              triggerRef: deleteCameraTriggerRef,
                              confirmTestId: 'nvr-confirm-delete-camera-btn',
                              onConfirm: () => handleConfirmDeleteCamera(cam),
                            });
                          }}
                        >
                          删除
                        </button>
                      </div>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
          </>
        ) : null}
      </div>

      {/* Storage & Engine Tab */}
      <SegmentedTabPanel idPrefix="nvr-workbench" optionId="storage" hidden={activeTab !== 'storage'}>
        {activeTab === 'storage' ? (
          <NvrStorageEngineView
            state={state}
            runtimeCtx={runtimeCtx}
            selectedRecordingDir={selectedRecordingDir}
            onSelectFolderClick={() => {
              setFolderModalOpen(true);
              void handleBrowseDirectories();
            }}
            onStorageSaved={(nextStorage: NvrStorageState) => {
              setSelectedRecordingDir(nextStorage.recordingDir);
              applyStateMutation((prev) => ({
                ...prev,
                deviceTimeZone: nextStorage.deviceTimeZone ?? prev.deviceTimeZone,
                storage: nextStorage,
                engine: { ...prev.engine, storageConfigured: Boolean(nextStorage.recordingDir) },
              }));
            }}
            onEngineUpdated={(nextEngine: NvrEngineState) => {
              applyStateMutation((prev) => ({ ...prev, engine: nextEngine }));
            }}
            onAlertsSaved={(nextAlerts: NvrAlertsConfig) => {
              applyStateMutation((prev) => ({ ...prev, alerts: nextAlerts }));
            }}
          />
        ) : null}
      </SegmentedTabPanel>

      {/* Add/Edit Camera Modal */}
      <NvrCameraModal
        isOpen={cameraModalOpen}
        editingCamera={editingCamera}
        runtimeCtx={runtimeCtx}
        triggerRef={cameraModalTriggerRef}
        onClose={() => setCameraModalOpen(false)}
        onSaved={(savedCam) => {
          applyStateMutation((prev) => {
            const exists = prev.cameras.some((c) => c.id === savedCam.id);
            return {
              ...prev,
              cameras: exists
                ? prev.cameras.map((c) => (c.id === savedCam.id ? savedCam : c))
                : [...prev.cameras, savedCam],
            };
          });
          toast(`已保存摄像机「${savedCam.name}」`);
        }}
      />

      {/* Confirm Delete Camera Modal */}
      <ConfirmActionModal {...confirmAction.modalProps} />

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
