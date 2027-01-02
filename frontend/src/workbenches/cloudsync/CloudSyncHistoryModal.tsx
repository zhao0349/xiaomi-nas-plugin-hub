import React from 'react';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import type {
  CloudSyncHistoryEntry,
  CloudSyncProviderId,
  CloudSyncTask,
} from '../../lib/pluginWorkbenches';
import {
  CLOUD_SYNC_HISTORY_DIRECTION_LABEL,
  CLOUD_SYNC_HISTORY_STATUS_META,
  formatCloudSyncBytes,
  formatCloudSyncHistoryTimestamp,
} from './presentationModel';

export interface CloudSyncHistoryModalProps {
  providerId: CloudSyncProviderId;
  historyModalTask: CloudSyncTask | null;
  historyModalTriggerId: string;
  historyEntries: CloudSyncHistoryEntry[];
  historyPage: number;
  historyTotal: number;
  historyTotalPages: number;
  historyLoading: boolean;
  historyError: string | null;
  onFetchPage: (taskId: string, page: number) => void;
  onClose: () => void;
}

export const CloudSyncHistoryModal: React.FC<CloudSyncHistoryModalProps> = ({
  providerId,
  historyModalTask,
  historyModalTriggerId,
  historyEntries,
  historyPage,
  historyTotal,
  historyTotalPages,
  historyLoading,
  historyError,
  onFetchPage,
  onClose,
}) => (
  <HyperGlassModal
    isOpen={Boolean(historyModalTask)}
    modalId={`cloudsync-history-modal-${providerId}`}
    title={historyModalTask ? `传输历史 · ${historyModalTask.name}` : '传输历史'}
    triggerElementId={historyModalTriggerId || undefined}
    backdropTestId="cloudsync-history-modal"
    closeAriaLabel="关闭传输历史弹窗"
    closeButtonAutoFocus
    onClose={onClose}
    footer={({ onRequestClose }) => (
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 10,
          width: '100%',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <button
            type="button"
            className="hg-btn hg-btn-sm"
            disabled={historyLoading || historyPage <= 1 || !historyModalTask}
            onClick={() => historyModalTask && onFetchPage(historyModalTask.id, historyPage - 1)}
            data-testid="cloudsync-history-prev-btn"
          >
            上一页
          </button>
          <span
            className="hg-tabular-nums"
            style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}
            data-testid="cloudsync-history-page-info"
          >
            第 {historyPage} / {historyTotalPages} 页（共 {historyTotal} 条）
          </span>
          <button
            type="button"
            className="hg-btn hg-btn-sm"
            disabled={historyLoading || historyPage >= historyTotalPages || !historyModalTask}
            onClick={() => historyModalTask && onFetchPage(historyModalTask.id, historyPage + 1)}
            data-testid="cloudsync-history-next-btn"
          >
            下一页
          </button>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <button
            type="button"
            className="hg-btn hg-btn-sm"
            disabled={historyLoading || !historyModalTask}
            onClick={() => historyModalTask && onFetchPage(historyModalTask.id, historyPage)}
            data-testid="cloudsync-history-refresh-btn"
          >
            {historyLoading ? '加载中…' : '刷新'}
          </button>
          <button type="button" className="hg-btn hg-btn-primary hg-btn-sm" onClick={onRequestClose}>
            关闭
          </button>
        </div>
      </div>
    )}
  >
    <div className="hg-workbench-stack" style={{ gap: 10 }}>
      {historyError ? (
        <div className="hg-modal-danger-box" role="alert" data-testid="cloudsync-history-error">
          {historyError}
        </div>
      ) : null}

      {historyLoading && historyEntries.length === 0 ? (
        <div className="hg-modal-info-box" style={{ textAlign: 'center', padding: '20px 16px' }}>
          正在读取传输历史…
        </div>
      ) : historyEntries.length === 0 ? (
        <div
          className="hg-modal-info-box"
          style={{ textAlign: 'center', padding: '20px 16px' }}
          data-testid="cloudsync-history-empty"
        >
          暂无传输历史记录
        </div>
      ) : (
        <div
          className="hg-workbench-stack"
          style={{ gap: 8 }}
          data-testid="cloudsync-history-list"
        >
          {historyEntries.map((entry) => {
            const statusMeta = CLOUD_SYNC_HISTORY_STATUS_META[entry.status] ?? {
              label: entry.status,
              pillClass: 'hg-pill-system',
            };
            const dirLabel = CLOUD_SYNC_HISTORY_DIRECTION_LABEL[entry.direction] ?? entry.direction;
            return (
              <div
                key={entry.id}
                className="hg-dm-drive-card"
                style={{ padding: '10px 12px' }}
                data-testid={`cloudsync-history-row-${entry.id}`}
              >
                <div
                  style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 8,
                  }}
                >
                  <span
                    className="hg-tabular-nums"
                    style={{
                      fontWeight: 600,
                      fontSize: 13,
                      color: 'var(--text-primary)',
                      overflowWrap: 'anywhere',
                    }}
                  >
                    {entry.path}
                  </span>
                  <span className={`hg-dm-status-pill ${statusMeta.pillClass}`}>
                    {statusMeta.label}
                  </span>
                </div>
                <div
                  className="hg-tabular-nums"
                  style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    gap: 12,
                    marginTop: 4,
                    fontSize: 12,
                    color: 'var(--text-secondary)',
                  }}
                >
                  <span>方向：{dirLabel}</span>
                  <span>大小：{formatCloudSyncBytes(entry.bytes)}</span>
                  <span>时间：{formatCloudSyncHistoryTimestamp(entry.timestamp)}</span>
                </div>
                {entry.reason ? (
                  <div
                    style={{
                      marginTop: 4,
                      fontSize: 12,
                      color: 'var(--text-muted)',
                      overflowWrap: 'anywhere',
                    }}
                  >
                    {entry.reason}
                  </div>
                ) : null}
              </div>
            );
          })}
        </div>
      )}
    </div>
  </HyperGlassModal>
);
