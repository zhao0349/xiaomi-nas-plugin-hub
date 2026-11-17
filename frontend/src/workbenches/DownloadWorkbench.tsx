import React, { useEffect, useRef, useState } from 'react';
import { FolderBrowserModal } from '../components/FolderBrowserModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import { useModalKeyboardFocus } from '../components/useModalKeyboardFocus';
import {
  DEFAULT_NAS_DIRECTORIES,
  DOWNLOAD_FILTER_OPTIONS,
  EMPTY_NAS_DIRECTORIES,
  type DownloadTaskFilter,
  type DownloadTaskItem,
  filterDownloadTasks,
  formatWorkbenchMutationFeedback,
  inferDownloadTaskName,
  resolveTaskProgressPresentation,
  stepSpeedLimitValue,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';

export interface DownloadWorkbenchProps {
  providerId: 'qbittorrent' | 'motrix';
  executionMode?: WorkbenchExecutionMode;
}

const SEED_QBITTORRENT_TASKS: DownloadTaskItem[] = [
  {
    id: 'qb-task-1',
    name: 'Ubuntu-24.04.2-live-server-arm64.iso',
    sizeText: '2.64 GiB',
    downloadSpeedText: '38.4 MiB/s',
    uploadSpeedText: '4.2 MiB/s',
    etaText: '剩余 12 秒',
    percent: 92,
    serverConfirmedCompleted: false,
    status: 'transferring',
    category: 'downloading',
    savePath: '/nas/pool0/u10001/data/MediaLibrary',
    peersText: '种子 64 · 用户 18',
  },
  {
    id: 'qb-task-2',
    name: 'Xiaomi-NAS-4K-HDR-Demo-Reel-2026.mkv',
    sizeText: '18.50 GiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '1.8 MiB/s',
    etaText: '正在校验分片哈希',
    percent: 100,
    serverConfirmedCompleted: false,
    status: 'confirming',
    category: 'downloading',
    savePath: '/nas/pool0/u10001/data/FamilyVideo',
    peersText: '种子 42 · 用户 9',
  },
  {
    id: 'qb-task-3',
    name: 'OpenWrt-24.10-SDK-aarch64_cortex-a53.tar.zst',
    sizeText: '842 MiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '6.1 MiB/s',
    etaText: '做种中 (分享率 2.40)',
    percent: 100,
    serverConfirmedCompleted: true,
    status: 'completed',
    category: 'completed',
    savePath: '/nas/pool0/u10001/data/WorkArchive',
    peersText: '种子 19 · 用户 5',
  },
  {
    id: 'qb-task-4',
    name: 'Blender-4.4-Studio-Assets-Bundle.zip',
    sizeText: '6.10 GiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '0 B/s',
    etaText: '已手动暂停',
    percent: 46,
    serverConfirmedCompleted: false,
    status: 'paused',
    category: 'stopped',
    savePath: '/nas/pool0/u10001/data/Documents',
    peersText: '种子 0 · 用户 0',
  },
];

const SEED_MOTRIX_TASKS: DownloadTaskItem[] = [
  {
    id: 'mx-task-1',
    name: 'Debian-13-Trixie-arm64-netinst.iso',
    sizeText: '648 MiB',
    downloadSpeedText: '52.0 MiB/s',
    uploadSpeedText: '0 B/s',
    etaText: '剩余 4 秒 (16 线程 RPC)',
    percent: 96,
    serverConfirmedCompleted: false,
    status: 'transferring',
    category: 'downloading',
    savePath: '/nas/pool0/u10001/data/WorkArchive',
    peersText: 'HTTP/2 多连接并发 · 16 通道',
  },
  {
    id: 'mx-task-2',
    name: 'MiHome-Local-Firmware-Archive-2026Q1.tar.gz',
    sizeText: '4.12 GiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '0 B/s',
    etaText: '正在合并 Aria2 分片文件',
    percent: 100,
    serverConfirmedCompleted: false,
    status: 'confirming',
    category: 'downloading',
    savePath: '/nas/pool0/u10001/data/Documents',
    peersText: 'Aria2 RPC · 校验阶段',
  },
  {
    id: 'mx-task-3',
    name: 'DaVinci-Resolve-Studio-Sample-LUTs.7z',
    sizeText: '1.28 GiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '0 B/s',
    etaText: '已完成落盘校验',
    percent: 100,
    serverConfirmedCompleted: true,
    status: 'completed',
    category: 'completed',
    savePath: '/nas/pool0/u10001/data/MediaLibrary',
    peersText: '已完成 · SHA-256 一致',
  },
  {
    id: 'mx-task-4',
    name: 'Lossless-Classical-Symphony-Collection.flac.tar',
    sizeText: '9.40 GiB',
    downloadSpeedText: '0 B/s',
    uploadSpeedText: '0 B/s',
    etaText: '队列已停止',
    percent: 31,
    serverConfirmedCompleted: false,
    status: 'paused',
    category: 'stopped',
    savePath: '/nas/pool0/u10001/data/MediaLibrary',
    peersText: '已暂停 · 保留断点会话',
  },
];

export const DownloadWorkbench: React.FC<DownloadWorkbenchProps> = ({
  providerId,
  executionMode = 'live',
}) => {
  const isQb = providerId === 'qbittorrent';
  const [filter, setFilter] = useState<DownloadTaskFilter>('all');
  const [tasks, setTasks] = useState<DownloadTaskItem[]>(() =>
    executionMode === 'demo' ? (isQb ? SEED_QBITTORRENT_TASKS : SEED_MOTRIX_TASKS) : [],
  );

  useEffect(() => {
    setFilter('all');
    setTasks(executionMode === 'demo' ? (isQb ? SEED_QBITTORRENT_TASKS : SEED_MOTRIX_TASKS) : []);
    setDownloadLimitMib(isQb ? 80 : 120);
    setUploadLimitMib(isQb ? 20 : 30);
    setNewTaskModalOpen(false);
    setFolderModalOpen(false);
    setMagnetOrUrl(
      isQb
        ? 'magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Xiaomi-NAS-Linux-Image.iso'
        : 'https://mirrors.xiaomi.example.com/images/Xiaomi-NAS-SDK-2026.tar.zst',
    );
    setSavePath(executionMode === 'demo' ? '/nas/pool0/u10001/data/MediaLibrary' : '');
    setNotice(null);
  }, [executionMode, isQb]);
  const [downloadLimitMib, setDownloadLimitMib] = useState<number>(isQb ? 80 : 120);
  const [uploadLimitMib, setUploadLimitMib] = useState<number>(isQb ? 20 : 30);
  const [newTaskModalOpen, setNewTaskModalOpen] = useState<boolean>(false);
  const [folderModalOpen, setFolderModalOpen] = useState<boolean>(false);
  const [magnetOrUrl, setMagnetOrUrl] = useState<string>(
    isQb
      ? 'magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Xiaomi-NAS-Linux-Image.iso'
      : 'https://mirrors.xiaomi.example.com/images/Xiaomi-NAS-SDK-2026.tar.zst',
  );
  const [savePath, setSavePath] = useState<string>(() =>
    executionMode === 'demo' ? '/nas/pool0/u10001/data/MediaLibrary' : '',
  );
  const [notice, setNotice] = useState<string | null>(null);

  const newTaskDialogRef = useRef<HTMLDivElement | null>(null);

  const { restoreTriggerFocus: restoreNewTaskTriggerFocus } = useModalKeyboardFocus({
    layerId: `download-new-task-modal-${providerId}`,
    isOpen: newTaskModalOpen,
    dialogRef: newTaskDialogRef,
    triggerElementId: 'download-open-new-task-btn',
    disabled: folderModalOpen,
    onCancel: () => {
      if (!folderModalOpen) {
        setNewTaskModalOpen(false);
      }
    },
  });

  const handleCloseNewTaskModal = () => {
    if (folderModalOpen) {
      return;
    }
    setNewTaskModalOpen(false);
    restoreNewTaskTriggerFocus();
  };

  const visibleTasks = filterDownloadTasks(tasks, filter);

  const handleStepDownloadLimit = (delta: number) => {
    const nextVal = stepSpeedLimitValue(downloadLimitMib, delta, 5, 500);
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `调整全局下载限速至 ${nextVal} MiB/s`,
      `已将全局下载限速调整为 ${nextVal} MiB/s`,
    );
    setNotice(feedback.message);
    if (!feedback.allowedInFrontend) {
      return;
    }
    setDownloadLimitMib(nextVal);
  };

  const handleStepUploadLimit = (delta: number) => {
    const nextVal = stepSpeedLimitValue(uploadLimitMib, delta, 1, 200);
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `调整全局上传限速至 ${nextVal} MiB/s`,
      `已将全局上传限速调整为 ${nextVal} MiB/s`,
    );
    setNotice(feedback.message);
    if (!feedback.allowedInFrontend) {
      return;
    }
    setUploadLimitMib(nextVal);
  };

  const handleTogglePauseResume = (taskId: string) => {
    const target = tasks.find((t) => t.id === taskId);
    if (!target) {
      return;
    }
    const actionText = target.category === 'stopped' ? '继续任务' : '暂停任务';
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `${actionText}「${target.name}」`,
      `已${actionText}「${target.name}」`,
    );
    if (!feedback.allowedInFrontend) {
      setNotice(feedback.message);
      return;
    }
    setTasks((prev) =>
      prev.map((item) => {
        if (item.id !== taskId) {
          return item;
        }
        if (item.category === 'stopped') {
          return {
            ...item,
            category: 'downloading',
            status: 'transferring',
            downloadSpeedText: '24.6 MiB/s',
            etaText: '已恢复传输',
          };
        }
        return {
          ...item,
          category: 'stopped',
          status: 'paused',
          downloadSpeedText: '0 B/s',
          uploadSpeedText: '0 B/s',
          etaText: '已手动暂停',
        };
      }),
    );
    setNotice(feedback.message);
  };

  const handleConfirmVerify = (taskId: string) => {
    const target = tasks.find((t) => t.id === taskId);
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `确认任务「${target?.name ?? taskId}」服务端落盘校验`,
      '已模拟服务端分片落盘校验完成，任务状态已更新为已完成。',
    );
    if (!feedback.allowedInFrontend) {
      setNotice(feedback.message);
      return;
    }
    setTasks((prev) =>
      prev.map((item) =>
        item.id === taskId
          ? {
              ...item,
              percent: 100,
              serverConfirmedCompleted: true,
              status: 'completed',
              category: 'completed',
              downloadSpeedText: '0 B/s',
              etaText: '服务端校验已完成',
            }
          : item,
      ),
    );
    setNotice(feedback.message);
  };

  const handleAddDownloadTask = () => {
    const trimmed = magnetOrUrl.trim();
    if (!trimmed) {
      return;
    }
    const safeName = inferDownloadTaskName(trimmed, tasks.length + 1);
    const feedback = formatWorkbenchMutationFeedback(
      executionMode,
      `新建下载任务「${safeName}」`,
      `已添加下载任务「${safeName}」至 ${savePath}`,
    );
    if (!feedback.allowedInFrontend) {
      setNewTaskModalOpen(false);
      restoreNewTaskTriggerFocus();
      setNotice(feedback.message);
      return;
    }

    const created: DownloadTaskItem = {
      id: `${providerId}-task-${Date.now()}`,
      name: safeName,
      sizeText: '1.92 GiB',
      downloadSpeedText: '31.5 MiB/s',
      uploadSpeedText: isQb ? '2.4 MiB/s' : '0 B/s',
      etaText: '剩余 48 秒',
      percent: 18,
      serverConfirmedCompleted: false,
      status: 'transferring',
      category: 'downloading',
      savePath,
      peersText: isQb ? '种子 28 · 用户 11' : 'Aria2 RPC · 16 线程并发',
    };
    setTasks((prev) => [created, ...prev]);
    setNewTaskModalOpen(false);
    restoreNewTaskTriggerFocus();
    setNotice(feedback.message);
  };

  return (
    <div className="hg-workbench-stack" data-testid={`download-workbench-${providerId}`}>
      {notice ? (
        <div className="hg-modal-info-box" role="status" data-testid="download-workbench-notice">
          {notice}
        </div>
      ) : null}

      {/* Top Overview & Global Speed Stepper Controls */}
      <section className="hg-dm-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="plugin-download" size={18} />
            </span>
            <div>
              <h3 className="hg-dm-panel-title">
                {isQb ? 'qBittorrent 极速下载工作台' : 'Motrix 多协议下载工作台'}
              </h3>
              <p className="hg-dm-panel-kicker">
                {isQb
                  ? 'BT / PT 磁力与种子任务队列管理 · 支持分片哈希完成确认与全局速率步进控制'
                  : 'Aria2 多线程 RPC 引擎 · HTTP / FTP / BT / 磁力链高速下载与 HyperGlass 主题桥接'}
              </p>
            </div>
          </div>

          <button
            id="download-open-new-task-btn"
            type="button"
            className="hg-btn hg-btn-primary"
            onClick={() => setNewTaskModalOpen(true)}
            data-testid="download-open-new-task-btn"
          >
            <HyperGlassIcon name="plus" size={15} />
            <span>新建下载任务</span>
          </button>
        </div>

        {/* Category I Inline SegmentedControl + Custom Stepper Speed Limits */}
        <div className="hg-wb-toolbar" style={{ marginBottom: 14 }}>
          <div
            className="hg-segmented-group"
            role="tablist"
            aria-label="下载任务状态筛选"
            data-testid="download-status-segmented"
          >
            {DOWNLOAD_FILTER_OPTIONS.map((opt) => {
              const active = filter === opt.value;
              return (
                <button
                  key={opt.value}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  className={`hg-segmented-btn ${active ? 'is-active' : ''}`}
                  onClick={() => setFilter(opt.value)}
                  data-testid={`download-filter-${opt.value}`}
                >
                  {opt.label}
                </button>
              );
            })}
          </div>

          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
            <div className="hg-stepper-box" data-testid="download-speed-stepper">
              <span style={{ fontSize: 12, color: 'var(--text-secondary)', fontWeight: 600 }}>
                下载限速
              </span>
              <button
                type="button"
                className="hg-stepper-btn"
                aria-label="降低下载限速"
                onClick={() => handleStepDownloadLimit(-10)}
                data-testid="download-limit-dec-btn"
              >
                −
              </button>
              <span className="hg-stepper-val" data-testid="download-limit-value">
                {executionMode === 'demo' ? `${downloadLimitMib} MiB/s` : '未读取'}
              </span>
              <button
                type="button"
                className="hg-stepper-btn"
                aria-label="提高下载限速"
                onClick={() => handleStepDownloadLimit(10)}
                data-testid="download-limit-inc-btn"
              >
                +
              </button>
            </div>

            <div className="hg-stepper-box" data-testid="upload-speed-stepper">
              <span style={{ fontSize: 12, color: 'var(--text-secondary)', fontWeight: 600 }}>
                上传限速
              </span>
              <button
                type="button"
                className="hg-stepper-btn"
                aria-label="降低上传限速"
                onClick={() => handleStepUploadLimit(-5)}
                data-testid="upload-limit-dec-btn"
              >
                −
              </button>
              <span className="hg-stepper-val" data-testid="upload-limit-value">
                {executionMode === 'demo' ? `${uploadLimitMib} MiB/s` : '未读取'}
              </span>
              <button
                type="button"
                className="hg-stepper-btn"
                aria-label="提高上传限速"
                onClick={() => handleStepUploadLimit(5)}
                data-testid="upload-limit-inc-btn"
              >
                +
              </button>
            </div>
          </div>
        </div>

        {/* Task List with Type B Task Completion Progress Bars */}
        <div className="hg-dm-docker-list" data-testid="download-task-list">
          {visibleTasks.length === 0 ? (
            <div className="hg-modal-info-box" data-testid="download-live-empty-state">
              {executionMode === 'live'
                ? '尚未获取到真实下载引擎任务快照（真实设备模式下不展示任何模拟下载或已完成任务）。'
                : '当前筛选条件下暂无下载任务。'}
            </div>
          ) : null}
          {visibleTasks.map((task) => {
            const progress = resolveTaskProgressPresentation(
              task.percent,
              task.serverConfirmedCompleted,
              task.status,
            );
            return (
              <div
                key={task.id}
                className="hg-dm-drive-card"
                data-testid={`download-task-card-${task.id}`}
              >
                <div className="hg-dm-drive-head">
                  <div className="hg-dm-drive-title-group">
                    <span className="hg-dm-drive-dev">{task.name}</span>
                    <span className="hg-dm-drive-model hg-tabular-nums">
                      体积 {task.sizeText} · 存储于 {task.savePath}
                    </span>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <span
                      className={`hg-dm-status-pill ${
                        progress.tone === 'success'
                          ? 'hg-pill-ok'
                          : progress.tone === 'warning'
                            ? 'hg-pill-warn'
                            : 'hg-pill-system'
                      }`}
                      data-testid={`download-task-status-${task.id}`}
                    >
                      {progress.statusText}
                    </span>
                    {progress.isIndeterminateConfirm && executionMode === 'demo' ? (
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm"
                        onClick={() => handleConfirmVerify(task.id)}
                        data-testid={`download-confirm-verify-${task.id}`}
                      >
                        模拟服务端确认
                      </button>
                    ) : null}
                    {!task.serverConfirmedCompleted ? (
                      <button
                        type="button"
                        className="hg-btn hg-btn-sm"
                        onClick={() => handleTogglePauseResume(task.id)}
                        data-testid={`download-toggle-pause-${task.id}`}
                      >
                        {task.category === 'stopped' ? '继续' : '暂停'}
                      </button>
                    ) : null}
                  </div>
                </div>

                <div className="hg-dm-docker-meta hg-tabular-nums">
                  <span>↓ {task.downloadSpeedText}</span>
                  <span>·</span>
                  <span>↑ {task.uploadSpeedText}</span>
                  <span>·</span>
                  <span>{task.etaText}</span>
                  <span>·</span>
                  <span>{task.peersText}</span>
                </div>

                <div className="hg-progress-wrap">
                  <div className="hg-progress-meta hg-tabular-nums">
                    <span>落盘路径：{task.savePath}</span>
                    <span>{progress.statusText}</span>
                  </div>
                  <div className="hg-progress-track">
                    <div
                      className={`hg-progress-fill ${
                        progress.tone === 'success'
                          ? 'hg-progress-tone-ok'
                          : progress.tone === 'warning'
                            ? 'hg-progress-tone-warn'
                            : 'hg-progress-tone-primary'
                      }`}
                      style={{ width: `${progress.widthPercent}%` }}
                      data-testid={`download-progress-fill-${task.id}`}
                    />
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </section>

      {/* New Download Task Modal + Nested FolderBrowserModal */}
      {newTaskModalOpen ? (
        <div
          className="hg-modal-backdrop"
          role="presentation"
          onClick={(e) => {
            if (e.target === e.currentTarget && !folderModalOpen) {
              handleCloseNewTaskModal();
            }
          }}
          data-testid="download-new-task-modal"
        >
          <div
            ref={newTaskDialogRef}
            className="hg-modal-dialog"
            role="dialog"
            aria-modal={folderModalOpen ? undefined : 'true'}
            aria-hidden={folderModalOpen ? 'true' : undefined}
            aria-labelledby="download-new-task-modal-title"
            tabIndex={-1}
          >
            <div className="hg-modal-header">
              <h3 id="download-new-task-modal-title" className="hg-modal-title">
                新建{isQb ? ' qBittorrent 磁力/种子' : ' Motrix 多协议'}下载任务
              </h3>
              <button
                type="button"
                className="hg-modal-close-btn"
                aria-label="关闭新建下载弹窗"
                onClick={handleCloseNewTaskModal}
                data-testid="download-new-task-close-btn"
              >
                <HyperGlassIcon name="close" size={16} />
              </button>
            </div>

            <div className="hg-modal-body">
              <div>
                <label className="hg-field-label" htmlFor="download-url-input">
                  下载链接（支持 magnet:? / HTTP / HTTPS / 种子特征码）
                </label>
                <input
                  id="download-url-input"
                  type="text"
                  className="hg-input hg-tabular-nums"
                  value={magnetOrUrl}
                  onChange={(e) => setMagnetOrUrl(e.target.value)}
                  data-testid="download-url-input"
                />
              </div>

              <div>
                <label className="hg-field-label" htmlFor="download-save-path-input">
                  NAS 落盘保存目录
                </label>
                <div className="hg-folder-new-row">
                  <input
                    id="download-save-path-input"
                    type="text"
                    readOnly
                    className="hg-input hg-tabular-nums"
                    value={savePath}
                    data-testid="download-save-path-input"
                  />
                  <button
                    id="download-choose-folder-btn"
                    type="button"
                    className="hg-btn"
                    onClick={() => setFolderModalOpen(true)}
                    data-testid="download-choose-folder-btn"
                  >
                    选择目录…
                  </button>
                </div>
              </div>
            </div>

            <div className="hg-modal-footer">
              <button
                type="button"
                className="hg-btn hg-btn-ghost"
                onClick={handleCloseNewTaskModal}
              >
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                onClick={handleAddDownloadTask}
                data-testid="download-submit-task-btn"
              >
                立即添加任务
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {folderModalOpen ? (
        <FolderBrowserModal
          modalId="download-save-folder-modal"
          title="选择下载任务保存目录"
          storageLabel="小米 NAS 本地存储池"
          directories={executionMode === 'demo' ? DEFAULT_NAS_DIRECTORIES : EMPTY_NAS_DIRECTORIES}
          initialPath={savePath}
          triggerElementId="download-choose-folder-btn"
          executionMode={executionMode}
          onCancel={() => setFolderModalOpen(false)}
          onConfirm={(selected) => {
            setSavePath(selected);
            setFolderModalOpen(false);
          }}
        />
      ) : null}
    </div>
  );
};
