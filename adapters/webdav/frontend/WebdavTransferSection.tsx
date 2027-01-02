import React from 'react';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { WorkbenchListState } from '../../../frontend/src/components/WorkbenchListState';
import {
  formatWebdavConnectionMeta,
  PROVIDERS,
  type SavedWebdavTask,
  type WebdavConnection,
} from './webdavModels';

export interface WebdavTransferSectionProps {
  actionError: string | null;
  loadingStatus: boolean;
  mutationBusy: boolean;
  settingsLoaded: boolean;
  poolReady: boolean;
  availableConnections: readonly WebdavConnection[];
  savedTasks: readonly SavedWebdavTask[];
  onRefresh: () => void;
  onOpenCreateConnModal: () => void;
  onOpenTaskModal: () => void;
  onOpenEditConnModal: (conn: WebdavConnection) => void;
  onRequestDeleteConnection: (conn: WebdavConnection) => void;
  onRunTaskNow: (task: SavedWebdavTask) => void;
  onRequestDeleteTask: (task: SavedWebdavTask) => void;
}

export const WebdavTransferSection: React.FC<WebdavTransferSectionProps> = ({
  actionError,
  loadingStatus,
  mutationBusy,
  settingsLoaded,
  poolReady,
  availableConnections,
  savedTasks,
  onRefresh,
  onOpenCreateConnModal,
  onOpenTaskModal,
  onOpenEditConnModal,
  onRequestDeleteConnection,
  onRunTaskNow,
  onRequestDeleteTask,
}) => (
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
            onClick={onRefresh}
            data-testid="webdav-refresh-btn"
          >
            <HyperGlassIcon name="refresh" size={14} className={loadingStatus ? 'hg-spin' : ''} />
            <span>{loadingStatus ? '正在刷新…' : '刷新状态'}</span>
          </button>
          <button
            id="webdav-open-conn-modal-btn"
            type="button"
            className="hg-btn"
            onClick={onOpenCreateConnModal}
            data-testid="webdav-open-conn-modal-btn"
          >
            <HyperGlassIcon name="plus" size={15} />
            <span>添加远程连接</span>
          </button>
          <button
            id="webdav-open-task-modal-btn"
            type="button"
            className="hg-btn hg-btn-primary"
            onClick={onOpenTaskModal}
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
          <span className="hg-dm-status-pill hg-pill-system">
            {availableConnections.length} 个节点
          </span>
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
                  onClick={() => onOpenEditConnModal(conn)}
                  data-testid={`webdav-edit-conn-${conn.id}`}
                >
                  编辑
                </button>
                <button
                  id={`webdav-delete-conn-${conn.id}`}
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                  disabled={mutationBusy}
                  onClick={() => onRequestDeleteConnection(conn)}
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
                  onClick={() => onRunTaskNow(task)}
                  data-testid={`webdav-run-task-${task.id}`}
                >
                  {task.status === 'running' ? '同步中…' : '立即同步'}
                </button>
                <button
                  id={`webdav-delete-task-${task.id}`}
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                  disabled={mutationBusy || task.status === 'running'}
                  onClick={() => onRequestDeleteTask(task)}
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
);
