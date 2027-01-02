import React from 'react';
import {
  FolderBrowserModal,
  type FolderCreateSubfolderResponse,
} from '../../components/FolderBrowserModal';
import { HyperGlassModal } from '../../components/HyperGlassModal';
import { HyperGlassTextarea } from '../../components/HyperGlassTextarea';
import type { useFormValidation } from '../../lib/useFormValidation';
import {
  MAX_DOWNLOAD_BATCH_ITEMS,
  type DownloadTorrentSubmissionItem,
  type UnconfirmedDownloadSubmitItem,
  parseBatchDownloadUris,
} from './batchModel';
import type { DownloadProviderId } from './types';

export interface DownloadNewTaskModalProps {
  providerId: DownloadProviderId;
  isQb: boolean;
  isOpen: boolean;
  folderModalOpen: boolean;
  setFolderModalOpen: React.Dispatch<React.SetStateAction<boolean>>;
  mutationBusy: boolean;
  loadingStatus: boolean;
  newTaskFormRef: React.RefObject<HTMLDivElement | null>;
  newTaskErrorId: string;
  newTaskValidation: ReturnType<typeof useFormValidation<'url' | 'savePath'>>;
  magnetOrUrl: string;
  setMagnetOrUrl: React.Dispatch<React.SetStateAction<string>>;
  selectedTorrents: DownloadTorrentSubmissionItem<File>[];
  setSelectedTorrents: React.Dispatch<React.SetStateAction<DownloadTorrentSubmissionItem<File>[]>>;
  torrentFileInputRef: React.RefObject<HTMLInputElement | null>;
  savePath: string;
  setSavePath: React.Dispatch<React.SetStateAction<string>>;
  unconfirmedSubmitItems: UnconfirmedDownloadSubmitItem[];
  setUnconfirmedSubmitItems: React.Dispatch<React.SetStateAction<UnconfirmedDownloadSubmitItem[]>>;
  nasDirectories: readonly string[];
  loadingDirectories: boolean;
  dirLoadError: string | null;
  onClose: () => void;
  onSubmit: () => void;
  onSelectTorrentFiles: (files: FileList | null) => void;
  onRefreshUnconfirmed: () => void;
  onBrowseDirectory: (dirPath: string) => Promise<void>;
  onCreateSubfolder: (parentPath: string, name: string) => Promise<FolderCreateSubfolderResponse>;
  onInvalidateDirBrowse: () => void;
}

export const DownloadNewTaskModal: React.FC<DownloadNewTaskModalProps> = ({
  providerId,
  isQb,
  isOpen,
  folderModalOpen,
  setFolderModalOpen,
  mutationBusy,
  loadingStatus,
  newTaskFormRef,
  newTaskErrorId,
  newTaskValidation,
  magnetOrUrl,
  setMagnetOrUrl,
  selectedTorrents,
  setSelectedTorrents,
  torrentFileInputRef,
  savePath,
  setSavePath,
  unconfirmedSubmitItems,
  setUnconfirmedSubmitItems,
  nasDirectories,
  loadingDirectories,
  dirLoadError,
  onClose,
  onSubmit,
  onSelectTorrentFiles,
  onRefreshUnconfirmed,
  onBrowseDirectory,
  onCreateSubfolder,
  onInvalidateDirBrowse,
}) => (
  <>
    <HyperGlassModal
      isOpen={isOpen}
      modalId={`download-new-task-modal-${providerId}`}
      title={`新建${isQb ? ' qBittorrent 磁力/种子' : ' Motrix 多协议'}下载任务`}
      coveredByNestedModal={folderModalOpen}
      closeDisabled={mutationBusy}
      triggerElementId="download-open-new-task-btn"
      backdropTestId="download-new-task-modal"
      closeAriaLabel="关闭新建下载弹窗"
      closeTestId="download-new-task-close-btn"
      onClose={onClose}
      footerError={newTaskValidation.activeError}
      footerErrorId={newTaskErrorId}
      footerErrorTestId="download-new-task-error"
      footer={({ onRequestClose }) => (
        <>
          <button type="button" className="hg-btn" disabled={mutationBusy} onClick={onRequestClose}>
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={mutationBusy}
            onClick={onSubmit}
            data-testid="download-submit-task-btn"
          >
            {mutationBusy ? '正在添加…' : '立即添加任务'}
          </button>
        </>
      )}
    >
      <div ref={newTaskFormRef} className="hg-workbench-stack" style={{ gap: 14 }}>
        <div>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
            <label className="hg-field-label" htmlFor="download-url-input" style={{ marginBottom: 0 }}>
              {isQb
                ? '下载链接（每行一条，最多 50 条；支持 magnet:? 磁力链接或 HTTP / HTTPS 种子地址）'
                : '下载链接（每行一条，最多 50 条；支持 magnet:? 磁力链接或 HTTP / HTTPS 文件直链）'}
            </label>
            <span
              className="hg-tabular-nums"
              style={{ fontSize: 12, color: 'var(--text-secondary)', whiteSpace: 'nowrap' }}
              data-testid="download-url-count"
            >
              {parseBatchDownloadUris(magnetOrUrl).length} / {MAX_DOWNLOAD_BATCH_ITEMS}
            </span>
          </div>
          <HyperGlassTextarea
            id="download-url-input"
            rows={4}
            className="hg-tabular-nums"
            style={{ marginTop: 6 }}
            disabled={mutationBusy}
            placeholder={
              isQb
                ? '每行输入一条链接，例如：\nmagnet:?xt=urn:btih:...\nhttps://example.org/image.torrent'
                : '每行输入一条 HTTP / HTTPS 下载链接或 magnet:? 磁力链接'
            }
            value={magnetOrUrl}
            {...newTaskValidation.getFieldAriaProps('url', { errorId: newTaskErrorId })}
            onChange={(e) => {
              setMagnetOrUrl(e.target.value);
              newTaskValidation.clearFieldError('url');
            }}
            data-testid="download-url-input"
          />
        </div>

        <div>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8 }}>
            <span className="hg-field-label" style={{ marginBottom: 0 }}>
              本地 .torrent 种子文件（可选，最多 {MAX_DOWNLOAD_BATCH_ITEMS} 个）
            </span>
            <span
              className="hg-tabular-nums"
              style={{ fontSize: 12, color: 'var(--text-secondary)' }}
              data-testid="download-torrent-count"
            >
              {selectedTorrents.length} / {MAX_DOWNLOAD_BATCH_ITEMS}
            </span>
          </div>
          <input
            ref={torrentFileInputRef}
            type="file"
            accept=".torrent,application/x-bittorrent"
            multiple
            style={{ display: 'none' }}
            onChange={(e) => onSelectTorrentFiles(e.target.files)}
            data-testid="download-torrent-file-input"
          />
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginTop: 6, alignItems: 'center' }}>
            <button
              type="button"
              className="hg-btn hg-btn-sm"
              disabled={mutationBusy || selectedTorrents.length >= MAX_DOWNLOAD_BATCH_ITEMS}
              onClick={() => torrentFileInputRef.current?.click()}
              data-testid="download-pick-torrent-btn"
            >
              选择 .torrent 文件…
            </button>
            {selectedTorrents.length > 0 ? (
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={mutationBusy}
                onClick={() => setSelectedTorrents([])}
                data-testid="download-clear-torrents-btn"
              >
                清空已选 ({selectedTorrents.length})
              </button>
            ) : null}
          </div>
          {selectedTorrents.length > 0 ? (
            <div
              style={{
                display: 'flex',
                flexWrap: 'wrap',
                gap: 6,
                marginTop: 8,
                maxHeight: 110,
                overflowY: 'auto',
              }}
              data-testid="download-selected-torrents-list"
            >
              {selectedTorrents.map((item) => (
                <span
                  key={item.id}
                  style={{
                    display: 'inline-flex',
                    alignItems: 'center',
                    gap: 6,
                    padding: '3px 8px',
                    borderRadius: 999,
                    fontSize: 12,
                    background: 'var(--surface-muted, rgba(128,128,128,0.14))',
                    maxWidth: '100%',
                  }}
                >
                  <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', maxWidth: 220 }}>
                    {item.name}
                  </span>
                  <button
                    type="button"
                    aria-label={`移除 ${item.name}`}
                    disabled={mutationBusy}
                    onClick={() =>
                      setSelectedTorrents((prev) => prev.filter((entry) => entry.id !== item.id))
                    }
                    style={{
                      border: 'none',
                      background: 'transparent',
                      color: 'inherit',
                      cursor: 'pointer',
                      padding: 0,
                      lineHeight: 1,
                      fontSize: 13,
                    }}
                  >
                    ×
                  </button>
                </span>
              ))}
            </div>
          ) : null}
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
              {...newTaskValidation.getFieldAriaProps('savePath', { errorId: newTaskErrorId })}
              data-testid="download-save-path-input"
            />
            <button
              id="download-choose-folder-btn"
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={() => setFolderModalOpen(true)}
              data-testid="download-choose-folder-btn"
            >
              选择目录…
            </button>
          </div>
        </div>
        {unconfirmedSubmitItems.length > 0 ? (
          <div
            role="status"
            className="hg-modal-info-box"
            data-testid="download-unconfirmed-notice"
          >
            <div style={{ fontWeight: 600, marginBottom: 4 }}>
              以下 {unconfirmedSubmitItems.length} 项因连接超时或中断处于待核实状态（下载引擎可能已接单，请先刷新任务列表核实后再决定是否重提）：
            </div>
            <div style={{ fontSize: 12, wordBreak: 'break-all', marginBottom: 8 }}>
              {unconfirmedSubmitItems.slice(0, 5).map((item) => item.label).join('、')}
              {unconfirmedSubmitItems.length > 5 ? ` 等 ${unconfirmedSubmitItems.length} 项` : ''}
            </div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={loadingStatus || mutationBusy}
                onClick={onRefreshUnconfirmed}
                data-testid="download-unconfirmed-refresh-btn"
              >
                {loadingStatus ? '刷新核实中…' : '刷新任务列表核实'}
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={loadingStatus || mutationBusy}
                onClick={() => setUnconfirmedSubmitItems([])}
                data-testid="download-unconfirmed-dismiss-btn"
              >
                已核对 / 放弃提示
              </button>
            </div>
          </div>
        ) : null}
      </div>
    </HyperGlassModal>

    {folderModalOpen ? (
      <FolderBrowserModal
        modalId="download-save-folder-modal"
        title="选择下载任务保存目录"
        storageLabel="小米 NAS 本地存储池"
        directories={nasDirectories}
        initialPath={savePath}
        triggerElementId="download-choose-folder-btn"
        loadingDirectories={loadingDirectories}
        loadError={dirLoadError}
        onBrowseDirectory={onBrowseDirectory}
        onCreateSubfolder={onCreateSubfolder}
        onCancel={() => {
          onInvalidateDirBrowse();
          setFolderModalOpen(false);
        }}
        onConfirm={(selected) => {
          onInvalidateDirBrowse();
          setSavePath(selected);
          newTaskValidation.clearFieldError('savePath');
          setFolderModalOpen(false);
        }}
      />
    ) : null}
  </>
);
