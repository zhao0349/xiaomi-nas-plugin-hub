import React, { useEffect, useState } from 'react';
import { AdaptivePicker } from '../components/AdaptivePicker';
import { FolderBrowserModal } from '../components/FolderBrowserModal';
import { HyperGlassIcon } from '../components/HyperGlassIcon';
import {
  DEFAULT_NAS_DIRECTORIES,
  PC_BACKUP_MOBILE_GUIDANCE_TEXT,
  PC_BACKUP_STEP_1_TITLE,
  type PcBackupJobItem,
  resolvePcBackupSourceStepMode,
  resolveTaskProgressPresentation,
  WEBDAV_SCHEDULE_OPTIONS,
  type WebdavSchedule,
} from '../lib/m5cWorkbenches';

const SEED_PC_JOBS: PcBackupJobItem[] = [
  {
    id: 'pc-job-1',
    pcName: 'Xiaomi-Book-Pro-16',
    sourcePath: 'C:\\Users\\Designer\\Documents\\StudioProjects',
    nasTargetPath: '/MiShare/WorkArchive/StudioProjects',
    scheduleLabel: '每 6 小时增量同步',
    addedFiles: 42,
    modifiedFiles: 18,
    unchangedFiles: 3810,
    transferredBytesText: '1.84 GB / 1.84 GB',
    percent: 100,
    serverConfirmedCompleted: false,
    status: 'confirming',
    lastSyncAt: '正在校验远端快照完整性…',
  },
  {
    id: 'pc-job-2',
    pcName: 'Desktop-Workstation-RTX',
    sourcePath: 'D:\\ LightroomCatalog\\2026_RAW',
    nasTargetPath: '/MiShare/Photos/Lightroom_RAW',
    scheduleLabel: '每 24 小时增量同步',
    addedFiles: 128,
    modifiedFiles: 6,
    unchangedFiles: 12450,
    transferredBytesText: '14.20 GB / 14.20 GB',
    percent: 100,
    serverConfirmedCompleted: true,
    status: 'completed',
    lastSyncAt: '今日 04:00 完成 · 零差异',
  },
];

export const PcBackupWorkbench: React.FC = () => {
  const [isMobileViewport, setIsMobileViewport] = useState<boolean>(() =>
    typeof window !== 'undefined' ? window.innerWidth < 640 : false,
  );
  const [localPcPath, setLocalPcPath] = useState<string>(
    'C:\\Users\\Xiaomi\\Pictures\\CameraRoll',
  );
  const [nasTargetPath, setNasTargetPath] = useState<string>('/MiShare/Photos');
  const [schedule, setSchedule] = useState<WebdavSchedule>('6h');
  const [folderModalOpen, setFolderModalOpen] = useState<boolean>(false);
  const [jobs, setJobs] = useState<PcBackupJobItem[]>(SEED_PC_JOBS);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    const handleResize = () => {
      setIsMobileViewport(window.innerWidth < 640);
    };
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, []);

  const step1Mode = resolvePcBackupSourceStepMode(isMobileViewport);

  const handleSelectNativePcFolder = async () => {
    try {
      const res = await fetch('./api/select-folder', {
        method: 'POST',
        headers: { Accept: 'application/json' },
      });
      if (res.ok) {
        const data = await res.json();
        if (data && typeof data.path === 'string' && data.path.trim()) {
          setLocalPcPath(data.path.trim());
          setNotice(`已从本机桌面桥接选择文件夹：${data.path.trim()}`);
          return;
        }
      }
    } catch {
      // Fallback when desktop companion bridge is not running locally
    }
    const samplePath = 'D:\\CreativeWorkspace\\2026_Design_Source';
    setLocalPcPath(samplePath);
    setNotice(`已选择这台电脑上的源目录：${samplePath}`);
  };

  const handleCreateJob = () => {
    if (!localPcPath.trim() || !nasTargetPath.trim()) {
      return;
    }
    const scheduleOption = WEBDAV_SCHEDULE_OPTIONS.find((o) => o.value === schedule);
    const newJob: PcBackupJobItem = {
      id: `pc-job-${Date.now()}`,
      pcName: 'Current-PC-Client',
      sourcePath: localPcPath.trim(),
      nasTargetPath: nasTargetPath.trim(),
      scheduleLabel: `${scheduleOption?.label ?? '每 6 小时'}增量同步`,
      addedFiles: 19,
      modifiedFiles: 4,
      unchangedFiles: 640,
      transferredBytesText: '480 MB / 505 MB',
      percent: 95,
      serverConfirmedCompleted: false,
      status: 'transferring',
      lastSyncAt: '正在传输增量分块 (95%)…',
    };
    setJobs((prev) => [newJob, ...prev]);
    setNotice(`已创建 PC 备份任务：${localPcPath} → NAS (${nasTargetPath})`);
  };

  return (
    <div className="hg-workbench-stack" data-testid="pcbackup-workbench">
      {notice ? (
        <div className="hg-modal-info-box" role="status" data-testid="pcbackup-notice">
          {notice}
        </div>
      ) : null}

      {/* Step 1-3 Backup Creation Wizard */}
      <section className="hg-dm-panel" data-testid="pcbackup-wizard-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="pc-sync" size={18} />
            </span>
            <div>
              <h3 className="hg-dm-panel-title" data-testid="pcbackup-step1-title">
                {PC_BACKUP_STEP_1_TITLE}
              </h3>
              <p className="hg-dm-panel-kicker">
                明确区分「这台电脑上的源目录」与「小米 NAS 目标存储路径」，杜绝跨端歧义
              </p>
            </div>
          </div>
          <span className="hg-dm-status-pill hg-pill-system">支持断点续传与增量快照</span>
        </div>

        {step1Mode === 'mobile_cross_device_notice' ? (
          <div
            className="hg-modal-info-box"
            data-testid="pcbackup-mobile-guidance-card"
            style={{
              padding: '18px 16px',
              borderLeft: '3px solid var(--accent-primary)',
            }}
          >
            <strong style={{ display: 'block', marginBottom: 4, color: 'var(--text-primary)' }}>
              跨设备访问提示
            </strong>
            <span>{PC_BACKUP_MOBILE_GUIDANCE_TEXT}</span>
          </div>
        ) : (
          <div className="hg-wb-grid-2" data-testid="pcbackup-desktop-source-picker">
            <div
              className="hg-dropzone-box"
              onDragOver={(e) => e.preventDefault()}
              onDrop={(e) => {
                e.preventDefault();
                setLocalPcPath('D:\\DroppedFolder\\ProjectAssets');
                setNotice('已通过拖拽载入这台电脑上的文件夹：D:\\DroppedFolder\\ProjectAssets');
              }}
              data-testid="pcbackup-dropzone"
            >
              <HyperGlassIcon name="folder-plus" size={26} />
              <div style={{ fontWeight: 700, color: 'var(--text-primary)' }}>
                拖入这台电脑上的文件夹
              </div>
              <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                或通过本机文件对话窗直接选取源路径
              </div>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                onClick={handleSelectNativePcFolder}
                data-testid="pcbackup-select-local-folder-btn"
              >
                <HyperGlassIcon name="folder" size={15} />
                <span>选择本机文件夹</span>
              </button>
            </div>

            <div className="hg-workbench-stack" style={{ justifyContent: 'space-between' }}>
              <div>
                <label className="hg-field-label" htmlFor="pcbackup-source-input">
                  这台电脑上的源目录路径
                </label>
                <input
                  id="pcbackup-source-input"
                  type="text"
                  className="hg-input hg-tabular-nums"
                  value={localPcPath}
                  onChange={(e) => setLocalPcPath(e.target.value)}
                />
              </div>

              <div>
                <label className="hg-field-label">2 · 选择小米 NAS 目标目录</label>
                <div className="hg-folder-new-row">
                  <input
                    type="text"
                    readOnly
                    className="hg-input hg-tabular-nums"
                    value={nasTargetPath}
                  />
                  <button
                    id="pcbackup-choose-nas-btn"
                    type="button"
                    className="hg-btn"
                    onClick={() => setFolderModalOpen(true)}
                    data-testid="pcbackup-choose-nas-btn"
                  >
                    选择目录…
                  </button>
                </div>
              </div>

              <div className="hg-wb-toolbar">
                <AdaptivePicker
                  label="3 · 自动备份计划"
                  sheetTitle="选择自动备份频率"
                  variant="wheel"
                  options={WEBDAV_SCHEDULE_OPTIONS}
                  value={schedule}
                  onChange={setSchedule}
                  testId="pcbackup-schedule-picker"
                />
                <button
                  type="button"
                  className="hg-btn hg-btn-primary"
                  onClick={handleCreateJob}
                  data-testid="pcbackup-create-job-btn"
                >
                  <HyperGlassIcon name="check-circle" size={15} />
                  <span>启动增量备份任务</span>
                </button>
              </div>
            </div>
          </div>
        )}
      </section>

      {/* Active Backup Jobs & Type B Task Completion ProgressBar */}
      <section className="hg-dm-panel">
        <div className="hg-dm-panel-head">
          <div className="hg-dm-panel-title-wrap">
            <span className="hg-dm-section-icon">
              <HyperGlassIcon name="storage-pool" size={18} />
            </span>
            <div>
              <h3 className="hg-dm-panel-title">增量备份任务与差异摘要</h3>
              <p className="hg-dm-panel-kicker">
                Type B 任务完成型进度条：传输中与 100% 校验确认阶段保持小米科技蓝，服务端确认完成后转为翡翠绿
              </p>
            </div>
          </div>
        </div>

        <div className="hg-dm-docker-list" data-testid="pcbackup-jobs-list">
          {jobs.map((job) => {
            const progress = resolveTaskProgressPresentation(
              job.percent,
              job.serverConfirmedCompleted,
              job.status,
            );
            return (
              <div
                key={job.id}
                className="hg-dm-drive-card"
                data-testid={`pcbackup-job-${job.id}`}
              >
                <div className="hg-dm-drive-head">
                  <div className="hg-dm-drive-title-group">
                    <span className="hg-dm-drive-dev">{job.pcName}</span>
                    <span className="hg-dm-drive-model">{job.sourcePath}</span>
                  </div>
                  <span
                    className={`hg-dm-status-pill ${
                      progress.tone === 'success' ? 'hg-pill-ok' : 'hg-pill-system'
                    }`}
                    data-testid={`pcbackup-job-status-${job.id}`}
                  >
                    {progress.statusText}
                  </span>
                </div>

                <div className="hg-dm-docker-meta hg-tabular-nums">
                  <span>NAS 目标：{job.nasTargetPath}</span>
                  <span>·</span>
                  <span>计划：{job.scheduleLabel}</span>
                  <span>·</span>
                  <span>已传输：{job.transferredBytesText}</span>
                </div>

                <div className="hg-progress-wrap">
                  <div className="hg-progress-meta hg-tabular-nums">
                    <span>{job.lastSyncAt}</span>
                    <span>{progress.statusText}</span>
                  </div>
                  <div className="hg-progress-track">
                    <div
                      className={`hg-progress-fill ${
                        progress.tone === 'success'
                          ? 'hg-progress-tone-ok'
                          : 'hg-progress-tone-primary'
                      }`}
                      style={{ width: `${progress.widthPercent}%` }}
                    />
                  </div>
                </div>

                <div className="hg-dm-drive-stats hg-tabular-nums">
                  <div className="hg-dm-drive-stat">
                    <span>新增文件</span>
                    <strong>+{job.addedFiles}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>修改文件</span>
                    <strong>~{job.modifiedFiles}</strong>
                  </div>
                  <div className="hg-dm-drive-stat">
                    <span>未变更跳过</span>
                    <strong>{job.unchangedFiles}</strong>
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </section>

      {folderModalOpen ? (
        <FolderBrowserModal
          modalId="pcbackup-nas-folder-modal"
          title="选择小米 NAS 备份目标目录"
          storageLabel="小米 NAS 本地存储池"
          directories={DEFAULT_NAS_DIRECTORIES}
          initialPath={nasTargetPath}
          triggerElementId="pcbackup-choose-nas-btn"
          onCancel={() => setFolderModalOpen(false)}
          onConfirm={(selected) => {
            setNasTargetPath(selected);
            setFolderModalOpen(false);
          }}
        />
      ) : null}
    </div>
  );
};
