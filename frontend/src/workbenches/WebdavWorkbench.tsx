import React, { useEffect, useMemo, useRef, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { FolderBrowserModal } from '../components/FolderBrowserModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { useModalKeyboardFocus } from '../components/useModalKeyboardFocus';
import {
  type AdaptivePickerOption,
  canSaveWebdavTask,
  computeWebdavRouteSummary,
  createInitialWebdavTaskForm,
  DEFAULT_NAS_DIRECTORIES,
  EMPTY_NAS_DIRECTORIES,
  formatWorkbenchMutationFeedback,
  SEED_WEBDAV_CONNECTIONS,
  setWebdavConnection,
  setWebdavDirection,
  setWebdavDirectoryPath,
  WEBDAV_SCHEDULE_OPTIONS,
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
}

export const WebdavWorkbench: React.FC<WebdavWorkbenchProps> = ({
  executionMode = 'live',
}) => {
  const availableConnections = useMemo(
    () => (executionMode === 'demo' ? SEED_WEBDAV_CONNECTIONS : []),
    [executionMode],
  );
  const [httpsEnabled, setHttpsEnabled] = useState(() => executionMode === 'demo');
  const [readOnlyGuest, setReadOnlyGuest] = useState(false);
  const [taskModalOpen, setTaskModalOpen] = useState(false);
  const [folderPickerTarget, setFolderPickerTarget] = useState<'nas' | 'remote' | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [formState, setFormState] = useState<WebdavTaskFormState>(() =>
    createInitialWebdavTaskForm(executionMode === 'demo' ? SEED_WEBDAV_CONNECTIONS : []),
  );
  const seedTasks: SavedWebdavTask[] = [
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
  const [savedTasks, setSavedTasks] = useState<SavedWebdavTask[]>(() =>
    executionMode === 'demo' ? seedTasks : [],
  );

  useEffect(() => {
    setSavedTasks(executionMode === 'demo' ? seedTasks : []);
    setHttpsEnabled(executionMode === 'demo');
    setReadOnlyGuest(false);
    setTaskModalOpen(false);
    setFormState(
      createInitialWebdavTaskForm(executionMode === 'demo' ? SEED_WEBDAV_CONNECTIONS : []),
    );
    setFolderPickerTarget(null);
    setNotice(null);
  }, [executionMode]);

  const handleToggleHttps = (nextValue: boolean) => {
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      '切换 WebDAV HTTPS 加密访问 (端口 5006)',
      `已${nextValue ? '启用' : '关闭'} WebDAV HTTPS 加密访问`,
    );
    setNotice(feedback.message);
    if (!feedback.allowedInFrontend) {
      return;
    }
    setHttpsEnabled(nextValue);
  };

  const handleToggleReadOnlyGuest = (nextValue: boolean) => {
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      '切换 WebDAV 家庭访客只读沙箱权限',
      `已${nextValue ? '启用' : '关闭'}家庭访客只读沙箱权限`,
    );
    setNotice(feedback.message);
    if (!feedback.allowedInFrontend) {
      return;
    }
    setReadOnlyGuest(nextValue);
  };

  const parentTaskDialogRef = useRef<HTMLDivElement | null>(null);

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
              label: '未读取到远程 WebDAV 连接（待连接）',
              description: '真实设备模式下不填充演示连接节点',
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

  const routeSummary = useMemo(
    () => computeWebdavRouteSummary(formState, availableConnections),
    [availableConnections, formState],
  );

  const canSave = useMemo(() => canSaveWebdavTask(formState), [formState]);

  const { restoreTriggerFocus: restoreTaskTriggerFocus } = useModalKeyboardFocus({
    layerId: 'webdav-parent-task-modal',
    isOpen: taskModalOpen,
    dialogRef: parentTaskDialogRef,
    triggerElementId: 'webdav-open-task-modal-btn',
    disabled: folderPickerTarget !== null,
    onCancel: () => {
      if (folderPickerTarget === null) {
        setTaskModalOpen(false);
      }
    },
  });

  const handleCloseParentTaskModal = () => {
    if (folderPickerTarget !== null) {
      // Child modal is on top; do not close parent
      return;
    }
    setTaskModalOpen(false);
    restoreTaskTriggerFocus();
  };

  const handleSaveTask = () => {
    if (!canSave) {
      return;
    }
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `保存 WebDAV 同步任务「${formState.name.trim()}」`,
      `已保存 WebDAV 同步任务「${formState.name.trim()}」`,
    );
    if (!feedback.allowedInFrontend) {
      setTaskModalOpen(false);
      restoreTaskTriggerFocus();
      setNotice(feedback.message);
      return;
    }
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
    restoreTaskTriggerFocus();
    setNotice(feedback.message);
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
              <p className="hg-dm-panel-kicker">
                提供本地 HTTPS WebDAV 挂载点与远端 WebDAV 存储节点双向定时同步
              </p>
            </div>
          </div>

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

        <div className="hg-wb-grid-2">
          <label className="hg-ups-switch-label">
            <div className="hg-ups-switch-copy">
              <span className="hg-ups-switch-title">
                启用 HTTPS 加密访问 (端口 5006)
                {executionMode === 'live' ? (
                  <span
                    className="hg-dm-status-pill hg-pill-warn"
                    style={{ marginLeft: 8 }}
                    data-testid="webdav-https-config-status"
                  >
                    未读取 · 待连接
                  </span>
                ) : null}
              </span>
              <span className="hg-ups-switch-note">
                {executionMode === 'live'
                  ? '当前状态未从服务端读取（待接入 WebDAV 配置查询接口） · 默认挂载地址：https://xiaomi-nas.local:5006/dav'
                  : '强制 TLS 1.3 传输加密，挂载地址：https://xiaomi-nas.local:5006/dav'}
              </span>
            </div>
            <span className="hg-ups-switch-control">
              <input
                type="checkbox"
                className="hg-ups-checkbox"
                checked={httpsEnabled}
                onChange={(e) => handleToggleHttps(e.target.checked)}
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
                    className="hg-dm-status-pill hg-pill-warn"
                    style={{ marginLeft: 8 }}
                    data-testid="webdav-guest-config-status"
                  >
                    未读取 · 待连接
                  </span>
                ) : null}
              </span>
              <span className="hg-ups-switch-note">
                {executionMode === 'live'
                  ? '当前状态未从服务端读取（待接入 WebDAV 配置查询接口） · 限制 guest 账号仅可只读访问机主授权的数据目录'
                  : '限制 guest 账号仅可只读访问机主数据目录（/nas/pool0/<owner>/data），禁止删除与覆写'}
              </span>
            </div>
            <span className="hg-ups-switch-control">
              <input
                type="checkbox"
                className="hg-ups-checkbox"
                checked={readOnlyGuest}
                onChange={(e) => handleToggleReadOnlyGuest(e.target.checked)}
                data-testid="webdav-readonly-guest-checkbox"
              />
              <span className="hg-ups-slider" />
            </span>
          </label>
        </div>
      </section>

      {/* Saved WebDAV Tasks */}
      <section className="hg-dm-panel">
        <div className="hg-dm-panel-head">
          <h3 className="hg-dm-panel-title">已配置的 WebDAV 备份任务</h3>
          <span className="hg-dm-status-pill hg-pill-ok">{savedTasks.length} 个任务就绪</span>
        </div>

        <div className="hg-dm-docker-list" data-testid="webdav-saved-tasks">
          {savedTasks.length === 0 ? (
            <div className="hg-modal-info-box" data-testid="webdav-live-empty-state">
              尚未获取到服务端已保存的 WebDAV 同步任务快照（真实设备模式下不展示模拟任务）。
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
                </div>
              </div>
            </div>
          ))}
        </div>
      </section>

      {/* Parent Modal: WebDAV Backup Task Modal (§3.3 Nested Modal & Connection Reset Contract) */}
      {taskModalOpen ? (
        <div
          className="hg-modal-overlay"
          role="presentation"
          onClick={(e) => {
            if (e.target === e.currentTarget) {
              handleCloseParentTaskModal();
            }
          }}
          data-testid="webdav-task-modal-overlay"
        >
          <div
            ref={parentTaskDialogRef}
            className="hg-modal-dialog hg-modal-wide"
            role="dialog"
            aria-modal={folderPickerTarget === null ? 'true' : undefined}
            aria-hidden={folderPickerTarget !== null ? 'true' : undefined}
            aria-labelledby="webdav-task-modal-title"
            tabIndex={-1}
            data-testid="webdav-task-modal"
          >
            {/* Zone 1: Sticky Header */}
            <div className="hg-modal-header">
              <div>
                <h3 id="webdav-task-modal-title" className="hg-modal-title">
                  新建 WebDAV 备份任务
                </h3>
                <p className="hg-modal-subtitle">
                  配置双向同步方向、远端 WebDAV 连接与两端目录映射
                </p>
              </div>
              <button
                type="button"
                className="hg-modal-close"
                aria-label="关闭新建任务弹窗"
                onClick={handleCloseParentTaskModal}
                data-testid="webdav-task-modal-close"
              >
                <HyperGlassIcon name="close" size={16} />
              </button>
            </div>

            {/* Zone 2: Scrollable Body */}
            <div className="hg-modal-body">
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
                  <div
                    className="hg-segmented"
                    role="radiogroup"
                    aria-label="备份方向"
                    data-testid="webdav-direction-segmented"
                  >
                    <button
                      type="button"
                      className={`hg-segmented-item ${
                        formState.direction === 'upload' ? 'is-active' : ''
                      }`}
                      onClick={() =>
                        setFormState((prev) => setWebdavDirection(prev, 'upload'))
                      }
                      data-testid="webdav-direction-upload"
                    >
                      NAS → 远程 · 上传
                    </button>
                    <button
                      type="button"
                      className={`hg-segmented-item ${
                        formState.direction === 'download' ? 'is-active' : ''
                      }`}
                      onClick={() =>
                        setFormState((prev) => setWebdavDirection(prev, 'download'))
                      }
                      data-testid="webdav-direction-download"
                    >
                      远程 → NAS · 下载
                    </button>
                  </div>
                </div>

                {/* Category III AdaptivePicker: Remote Connection (Name + Full URL) */}
                {availableConnections.length === 0 ? (
                  <div
                    className="hg-modal-info-box"
                    data-testid="webdav-live-no-connections-notice"
                  >
                    尚未从服务端读取已配置的远程 WebDAV 连接节点（真实设备模式下不展示预设演示连接）。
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
                      onClick={() => setFolderPickerTarget('nas')}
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
                      readOnly
                      className="hg-input hg-tabular-nums"
                      value={formState.remotePath}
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
            </div>

            {/* Zone 3: Sticky Footer */}
            <div className="hg-modal-footer">
              <button
                type="button"
                className="hg-btn"
                onClick={handleCloseParentTaskModal}
                data-testid="webdav-task-cancel-btn"
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                disabled={!canSave}
                onClick={handleSaveTask}
                data-testid="webdav-task-save-btn"
              >
                保存任务
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {/* Child Modal: Nested FolderBrowserModal on top of WebDAV Task Modal */}
      {taskModalOpen &&
      folderPickerTarget !== null &&
      (folderPickerTarget === 'nas' || activeConnection !== null) ? (
        <FolderBrowserModal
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
              ? (executionMode === 'demo' ? DEFAULT_NAS_DIRECTORIES : EMPTY_NAS_DIRECTORIES)
              : (activeConnection?.directories ?? EMPTY_NAS_DIRECTORIES)
          }
          initialPath={
            folderPickerTarget === 'nas'
              ? formState.nasPath
              : formState.remotePath || activeConnection?.directories[0] || '/'
          }
          triggerElementId={
            folderPickerTarget === 'nas'
              ? 'webdav-select-nas-dir-btn'
              : 'webdav-select-remote-dir-btn'
          }
          isTopModal={true}
          executionMode={executionMode}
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
