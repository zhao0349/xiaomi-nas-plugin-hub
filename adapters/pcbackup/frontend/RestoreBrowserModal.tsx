import React from 'react';
import { FolderBrowserModal } from '../../../frontend/src/components/FolderBrowserModal';
import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import {
  formatBytesHuman,
  formatUnixTime,
  type PcBackupBrowseEntry,
  type PcBackupFileVersionsResponse,
  type PcBackupJobItem,
} from './model';
import { formatVersionReason } from './presentationModel';

export interface CustomRestoreRequest {
  relPath: string;
  versionId: string | null;
}

export interface RestoreBrowserModalProps {
  restoreJob: PcBackupJobItem | null;
  browsePath: string;
  includeDeleted: boolean;
  browseEntries: readonly PcBackupBrowseEntry[];
  browseLoading: boolean;
  browseError: string | null;
  selectedFileRelPath: string | null;
  versionsData: PcBackupFileVersionsResponse | null;
  versionsLoading: boolean;
  restoreBusy: boolean;
  restoreActionError: string | null;
  customRestoreRequest: CustomRestoreRequest | null;
  nasDirectories: readonly string[];
  loadingDirectories: boolean;
  dirLoadError: string | null;
  onClose: () => void;
  onNavigatePath: (nextPath: string) => void;
  onToggleIncludeDeleted: (next: boolean) => void;
  onRefreshBrowse: () => void;
  onSelectFileVersions: (relPath: string) => void;
  onDownloadFile: (jobId: string, relPath: string, versionId?: string | null) => void;
  onRestoreVersion: (
    jobId: string,
    relPath: string,
    versionId: string | null,
    targetMode: 'original' | 'custom',
    targetDir?: string,
  ) => void;
  onOpenCustomRestore: (req: CustomRestoreRequest) => void;
  onCancelCustomRestore: () => void;
  onBrowseDirectories: (dir?: string) => void;
  onCreateSubfolder: (
    parentPath: string,
    name: string,
  ) => Promise<{ ok: boolean; path?: string; directories?: string[]; error?: string }>;
}

export const RestoreBrowserModal: React.FC<RestoreBrowserModalProps> = ({
  restoreJob,
  browsePath,
  includeDeleted,
  browseEntries,
  browseLoading,
  browseError,
  selectedFileRelPath,
  versionsData,
  versionsLoading,
  restoreBusy,
  restoreActionError,
  customRestoreRequest,
  nasDirectories,
  loadingDirectories,
  dirLoadError,
  onClose,
  onNavigatePath,
  onToggleIncludeDeleted,
  onRefreshBrowse,
  onSelectFileVersions,
  onDownloadFile,
  onRestoreVersion,
  onOpenCustomRestore,
  onCancelCustomRestore,
  onBrowseDirectories,
  onCreateSubfolder,
}) => {
  return (
    <>
      <HyperGlassModal
        isOpen={Boolean(restoreJob)}
        modalId="pcbackup-restore-modal"
        title="浏览与恢复备份文件"
        subtitle={
          restoreJob
            ? `${restoreJob.pcName} · ${restoreJob.nasTargetPath} · 历史归档 ${restoreJob.versionArchiveBytesText || formatBytesHuman(restoreJob.versionArchiveBytes ?? 0)}`
            : undefined
        }
        size="wide"
        closeDisabled={restoreBusy}
        dialogTestId="pcbackup-restore-dialog"
        onClose={onClose}
        footer={({ onRequestClose }) => (
          <button type="button" className="hg-btn" disabled={restoreBusy} onClick={onRequestClose}>
            关闭
          </button>
        )}
      >
        {restoreJob ? (
          <div className="hg-workbench-stack" style={{ gap: 12 }}>
            {/* Breadcrumb & Toolbar */}
            <div
              className="hg-wb-actions"
              style={{ justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}
            >
              <div className="hg-wb-actions" style={{ flexWrap: 'wrap', gap: 4 }}>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={browseLoading || browsePath === ''}
                  onClick={() => onNavigatePath('')}
                  data-testid="pcbackup-restore-root-btn"
                >
                  <HyperGlassIcon name="folder" size={14} />
                  <span>根目录</span>
                </button>
                {browsePath
                  ? browsePath.split('/').map((seg, idx, arr) => {
                      const target = arr.slice(0, idx + 1).join('/');
                      const isLast = idx === arr.length - 1;
                      return (
                        <React.Fragment key={target}>
                          <span style={{ color: 'var(--text-muted)' }}>/</span>
                          <button
                            type="button"
                            className="hg-btn hg-btn-sm"
                            disabled={browseLoading || isLast}
                            onClick={() => onNavigatePath(target)}
                          >
                            {seg}
                          </button>
                        </React.Fragment>
                      );
                    })
                  : null}
              </div>

              <div className="hg-wb-actions" style={{ flexWrap: 'wrap', gap: 8 }}>
                <HyperGlassCheckbox
                  id="pcbackup-restore-include-deleted"
                  checked={includeDeleted}
                  disabled={browseLoading}
                  onChange={onToggleIncludeDeleted}
                  label="显示已删除项目"
                  testId="pcbackup-restore-include-deleted"
                />
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  disabled={browseLoading}
                  onClick={onRefreshBrowse}
                  data-testid="pcbackup-restore-refresh-btn"
                >
                  <HyperGlassIcon name="refresh" size={14} className={browseLoading ? 'hg-spin' : ''} />
                  <span>刷新</span>
                </button>
              </div>
            </div>

            {browseError ? (
              <div className="hg-modal-danger-box" role="alert" data-testid="pcbackup-browse-error">
                {browseError}
              </div>
            ) : null}

            {restoreActionError ? (
              <div className="hg-modal-danger-box" role="alert" data-testid="pcbackup-restore-error">
                {restoreActionError}
              </div>
            ) : null}

            {/* Directory & File Entries */}
            <div
              className="hg-dm-docker-list"
              style={{ maxHeight: 280, overflowY: 'auto' }}
              data-testid="pcbackup-restore-entries"
            >
              {browseLoading ? (
                <div className="hg-modal-info-box">正在加载目录内容…</div>
              ) : browseEntries.length === 0 ? (
                <div className="hg-dm-empty-box" data-testid="pcbackup-restore-empty">
                  当前目录下暂无可浏览的备份文件{includeDeleted ? '' : '（可勾选上方「显示已删除项目」查找已删除文件）'}。
                </div>
              ) : (
                browseEntries.map((entry) => {
                  const isSelected = selectedFileRelPath === entry.relPath;
                  return (
                    <div
                      key={`${entry.kind}:${entry.relPath}`}
                      className="hg-route-summary-box"
                      style={{
                        padding: '8px 10px',
                        borderColor: isSelected ? 'var(--accent-primary, #3b82f6)' : undefined,
                      }}
                      data-testid={`pcbackup-browse-entry-${entry.name}`}
                    >
                      <div
                        className="hg-route-summary-row"
                        style={{ flexWrap: 'wrap', gap: 8, alignItems: 'center' }}
                      >
                        <div
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            gap: 8,
                            minWidth: 0,
                            flex: '1 1 200px',
                          }}
                        >
                          <HyperGlassIcon
                            name={entry.kind === 'dir' ? 'folder' : 'plugin-files'}
                            size={16}
                          />
                          {entry.kind === 'dir' ? (
                            <button
                              type="button"
                              className="hg-btn hg-btn-sm"
                              style={{ padding: '2px 8px' }}
                              onClick={() => onNavigatePath(entry.relPath)}
                            >
                              {entry.name}/
                            </button>
                          ) : (
                            <strong style={{ overflowWrap: 'anywhere' }}>{entry.name}</strong>
                          )}
                          {entry.deleted ? (
                            <span className="hg-dm-status-pill hg-pill-warn">已删除</span>
                          ) : null}
                          {entry.kind === 'file' && entry.versionCount > 0 ? (
                            <span className="hg-dm-status-pill hg-pill-system">
                              {entry.versionCount} 个历史版本
                            </span>
                          ) : null}
                        </div>

                        <div className="hg-wb-actions" style={{ gap: 6 }}>
                          {entry.kind === 'file' ? (
                            <>
                              <span
                                className="hg-tabular-nums"
                                style={{ fontSize: 12, color: 'var(--text-muted)' }}
                              >
                                {formatBytesHuman(entry.size)}
                              </span>
                              {!entry.deleted ? (
                                <button
                                  type="button"
                                  className="hg-btn hg-btn-sm"
                                  disabled={restoreBusy}
                                  onClick={() => onDownloadFile(restoreJob.id, entry.relPath, null)}
                                  data-testid={`pcbackup-download-current-${entry.name}`}
                                >
                                  <HyperGlassIcon name="download-install" size={14} />
                                  <span>下载</span>
                                </button>
                              ) : null}
                              <button
                                type="button"
                                className="hg-btn hg-btn-sm hg-btn-primary"
                                disabled={restoreBusy}
                                onClick={() => onSelectFileVersions(entry.relPath)}
                                data-testid={`pcbackup-inspect-versions-${entry.name}`}
                              >
                                <HyperGlassIcon name="rollback" size={14} />
                                <span>版本与恢复</span>
                              </button>
                            </>
                          ) : null}
                        </div>
                      </div>
                    </div>
                  );
                })
              )}
            </div>

            {/* Selected File Version History Inspector */}
            {selectedFileRelPath ? (
              <div
                className="hg-dm-drive-card"
                style={{ gap: 10 }}
                data-testid="pcbackup-version-history-panel"
              >
                <div className="hg-dm-drive-head" style={{ flexWrap: 'wrap' }}>
                  <div style={{ minWidth: 0 }}>
                    <strong>文件版本历史</strong>
                    <div className="hg-dm-drive-meta" style={{ overflowWrap: 'anywhere' }}>
                      {selectedFileRelPath}
                    </div>
                  </div>
                </div>

                {versionsLoading ? (
                  <div className="hg-modal-info-box">正在加载历史版本…</div>
                ) : versionsData ? (
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                    {versionsData.current.exists ? (
                      <div className="hg-route-summary-box" style={{ padding: '8px 10px' }}>
                        <div className="hg-route-summary-row" style={{ flexWrap: 'wrap', gap: 8 }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                            <span className="hg-dm-status-pill hg-pill-ok">当前最新镜像</span>
                            <span className="hg-tabular-nums" style={{ fontSize: 12.5 }}>
                              {formatBytesHuman(versionsData.current.size)} · {formatUnixTime(versionsData.current.mtime)}
                            </span>
                          </div>
                          <div className="hg-wb-actions" style={{ gap: 6 }}>
                            <button
                              type="button"
                              className="hg-btn hg-btn-sm"
                              disabled={restoreBusy}
                              onClick={() =>
                                onDownloadFile(restoreJob.id, versionsData.relPath, 'current')
                              }
                            >
                              下载
                            </button>
                            <button
                              type="button"
                              className="hg-btn hg-btn-sm"
                              disabled={restoreBusy}
                              onClick={() =>
                                onOpenCustomRestore({
                                  relPath: versionsData.relPath,
                                  versionId: 'current',
                                })
                              }
                            >
                              恢复到指定目录…
                            </button>
                          </div>
                        </div>
                      </div>
                    ) : (
                      <div className="hg-modal-info-box">
                        该文件当前在备份镜像中已删除，可从下方历史归档版本下载或一键恢复。
                      </div>
                    )}

                    {versionsData.versions.length === 0 ? (
                      <div style={{ fontSize: 12.5, color: 'var(--text-muted)' }}>
                        暂无已归档的历史版本。开启「按版本数」或「按天数」保留策略后，后续文件修改或删除前会自动归档旧版本。
                      </div>
                    ) : (
                      versionsData.versions.map((ver) => (
                        <div
                          key={ver.versionId}
                          className="hg-route-summary-box"
                          style={{ padding: '8px 10px' }}
                          data-testid={`pcbackup-version-row-${ver.versionId}`}
                        >
                          <div className="hg-route-summary-row" style={{ flexWrap: 'wrap', gap: 8 }}>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                              <span className="hg-dm-status-pill hg-pill-system">
                                第 {ver.generation} 代
                              </span>
                              <span className="hg-dm-status-pill hg-pill-neutral">
                                {formatVersionReason(ver.reason)}
                              </span>
                              <span className="hg-tabular-nums" style={{ fontSize: 12.5 }}>
                                {formatBytesHuman(ver.size)} · {formatUnixTime(ver.archivedAt)}
                              </span>
                            </div>
                            <div className="hg-wb-actions" style={{ gap: 6 }}>
                              <button
                                type="button"
                                className="hg-btn hg-btn-sm"
                                disabled={restoreBusy || !ver.available}
                                onClick={() =>
                                  onDownloadFile(restoreJob.id, versionsData.relPath, ver.versionId)
                                }
                                data-testid={`pcbackup-download-version-${ver.versionId}`}
                              >
                                下载
                              </button>
                              <button
                                type="button"
                                className="hg-btn hg-btn-sm hg-btn-primary"
                                disabled={restoreBusy || !ver.available}
                                onClick={() =>
                                  onRestoreVersion(
                                    restoreJob.id,
                                    versionsData.relPath,
                                    ver.versionId,
                                    'original',
                                  )
                                }
                                data-testid={`pcbackup-restore-original-${ver.versionId}`}
                              >
                                恢复到原路径
                              </button>
                              <button
                                type="button"
                                className="hg-btn hg-btn-sm"
                                disabled={restoreBusy || !ver.available}
                                onClick={() =>
                                  onOpenCustomRestore({
                                    relPath: versionsData.relPath,
                                    versionId: ver.versionId,
                                  })
                                }
                                data-testid={`pcbackup-restore-custom-${ver.versionId}`}
                              >
                                恢复到指定目录…
                              </button>
                            </div>
                          </div>
                        </div>
                      ))
                    )}
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>
        ) : null}
      </HyperGlassModal>

      {customRestoreRequest && restoreJob ? (
        <FolderBrowserModal
          modalId="pcbackup-restore-target-folder-modal"
          title="选择恢复目标 NAS 目录"
          storageLabel="小米 NAS 本地存储池"
          directories={nasDirectories}
          initialPath={restoreJob.nasTargetPath}
          loadingDirectories={loadingDirectories}
          loadError={dirLoadError}
          onBrowseDirectory={(dir) => onBrowseDirectories(dir)}
          onCreateSubfolder={onCreateSubfolder}
          onCancel={onCancelCustomRestore}
          onConfirm={(selectedDir) => {
            const req = customRestoreRequest;
            onCancelCustomRestore();
            onRestoreVersion(
              restoreJob.id,
              req.relPath,
              req.versionId,
              'custom',
              selectedDir,
            );
          }}
        />
      ) : null}
    </>
  );
};
