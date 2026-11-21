import React, { useEffect, useRef, useState } from 'react';
import { HyperGlassIcon } from './HyperGlassIcon';
import { useModalKeyboardFocus } from './useModalKeyboardFocus';
import {
  resolveCreateSubfolderAttempt,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';

export interface FolderCreateSubfolderResponse {
  ok: boolean;
  path?: string;
  directories?: string[];
  error?: string;
}

export interface FolderBrowserModalProps {
  modalId: string;
  title: string;
  storageLabel: string;
  directories: readonly string[];
  initialPath: string;
  triggerElementId?: string;
  isTopModal?: boolean;
  executionMode?: WorkbenchExecutionMode;
  loadingDirectories?: boolean;
  loadError?: string | null;
  onBrowseDirectory?: (dirPath: string) => Promise<void> | void;
  onCreateSubfolder?: (parentPath: string, name: string) => Promise<FolderCreateSubfolderResponse>;
  onCancel: () => void;
  onConfirm: (selectedPath: string) => void;
}

export const FolderBrowserModal: React.FC<FolderBrowserModalProps> = ({
  modalId,
  title,
  storageLabel,
  directories,
  initialPath,
  triggerElementId,
  isTopModal = true,
  executionMode = 'demo',
  loadingDirectories = false,
  loadError = null,
  onBrowseDirectory,
  onCreateSubfolder,
  onCancel,
  onConfirm,
}) => {
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const [selectedPath, setSelectedPath] = useState<string>(
    initialPath.trim() ? initialPath : (directories[0] ?? ''),
  );
  const [customSubfolder, setCustomSubfolder] = useState<string>('');
  const [availableDirs, setAvailableDirs] = useState<string[]>(() => [...directories]);
  const [subfolderNotice, setSubfolderNotice] = useState<string | null>(null);
  const [subfolderNoticeIsError, setSubfolderNoticeIsError] = useState<boolean>(false);
  const [creatingSubfolder, setCreatingSubfolder] = useState<boolean>(false);

  useEffect(() => {
    setAvailableDirs([...directories]);
    setSelectedPath((prev) => {
      if (initialPath.trim()) {
        return initialPath;
      }
      if (prev.trim() && directories.includes(prev)) {
        return prev;
      }
      return directories[0] ?? '';
    });
    setSubfolderNotice(null);
    setSubfolderNoticeIsError(false);
  }, [directories, initialPath]);

  const { restoreTriggerFocus } = useModalKeyboardFocus({
    layerId: modalId,
    isOpen: isTopModal,
    dialogRef,
    triggerElementId,
    onCancel,
  });

  const handleCancel = () => {
    onCancel();
    restoreTriggerFocus();
  };

  const handleConfirm = () => {
    if (!selectedPath.trim()) {
      return;
    }
    onConfirm(selectedPath);
    restoreTriggerFocus();
  };

  const handleAddSubfolder = async () => {
    if (executionMode === 'live' && onCreateSubfolder) {
      if (!customSubfolder || !customSubfolder.trim()) {
        return;
      }
      if (!selectedPath.trim()) {
        setSubfolderNotice('请先选择父级目录后再新建子目录');
        setSubfolderNoticeIsError(true);
        return;
      }
      if (
        customSubfolder.includes('/') ||
        customSubfolder.includes('\\') ||
        customSubfolder === '.' ||
        customSubfolder === '..' ||
        customSubfolder.length > 120 ||
        /[\x00-\x1f\x7f]/.test(customSubfolder)
      ) {
        setSubfolderNotice('子目录名称格式非法（禁止路径分隔符、.. 或控制字符）');
        setSubfolderNoticeIsError(true);
        return;
      }
      setCreatingSubfolder(true);
      setSubfolderNotice(null);
      setSubfolderNoticeIsError(false);
      try {
        const res = await onCreateSubfolder(selectedPath, customSubfolder);
        if (!res.ok || !res.path) {
          setSubfolderNotice(res.error || '新建子目录失败');
          setSubfolderNoticeIsError(true);
          return;
        }
        const nextList = Array.isArray(res.directories) && res.directories.length > 0
          ? res.directories
          : availableDirs.includes(res.path)
            ? availableDirs
            : [...availableDirs, res.path];
        setAvailableDirs(nextList);
        setSelectedPath(res.path);
        setCustomSubfolder('');
        setSubfolderNotice(`已创建子目录：${res.path}`);
        setSubfolderNoticeIsError(false);
      } catch (err) {
        setSubfolderNotice(err instanceof Error && err.message ? err.message : '新建子目录请求失败');
        setSubfolderNoticeIsError(true);
      } finally {
        setCreatingSubfolder(false);
      }
      return;
    }

    const attempt = resolveCreateSubfolderAttempt({
      executionMode,
      currentPath: selectedPath,
      customSubfolder,
      availableDirs,
    });
    if (attempt.message) {
      setSubfolderNotice(attempt.message);
      setSubfolderNoticeIsError(!attempt.allowed);
    } else {
      setSubfolderNotice(null);
      setSubfolderNoticeIsError(false);
    }
    if (!attempt.allowed) {
      return;
    }
    setAvailableDirs(attempt.nextDirectories);
    setSelectedPath(attempt.selectedPath);
    setCustomSubfolder('');
  };

  return (
    <div
      className="hg-modal-overlay hg-modal-nested"
      role="presentation"
      onClick={(event) => {
        if (event.target === event.currentTarget && isTopModal) {
          handleCancel();
        }
      }}
      data-testid="folder-browser-overlay"
    >
      <div
        ref={dialogRef}
        className="hg-modal-dialog hg-folder-browser-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby={`${modalId}-title`}
        data-testid="folder-browser-dialog"
      >
        {/* Zone 1: Sticky Header */}
        <div className="hg-modal-header">
          <div>
            <h3 id={`${modalId}-title`} className="hg-modal-title">
              {title}
            </h3>
            <p className="hg-modal-subtitle">存储位置：{storageLabel}</p>
          </div>
          <button
            type="button"
            className="hg-modal-close"
            aria-label="关闭目录选择器"
            onClick={handleCancel}
            data-testid="folder-browser-close"
          >
            <HyperGlassIcon name="close" size={16} />
          </button>
        </div>

        {/* Zone 2: Scrollable Body */}
        <div className="hg-modal-body">
          <div className="hg-folder-current-bar">
            <span className="hg-folder-current-label">当前选中路径</span>
            <code className="hg-folder-current-code" data-testid="folder-browser-selected-path">
              {selectedPath.trim() ? selectedPath : '未选择目录'}
            </code>
            {onBrowseDirectory && selectedPath.trim() ? (
              <button
                type="button"
                className="hg-btn hg-btn-sm"
                disabled={loadingDirectories}
                onClick={() => void onBrowseDirectory(selectedPath)}
                data-testid="folder-browser-drilldown-btn"
              >
                展开下级
              </button>
            ) : null}
          </div>

          {loadError ? (
            <div className="hg-modal-danger-box" role="alert" data-testid="folder-browser-load-error">
              {loadError}
            </div>
          ) : null}

          <div className="hg-folder-tree-list" role="listbox" aria-label={title}>
            {loadingDirectories && availableDirs.length === 0 ? (
              <div className="hg-modal-info-box" data-testid="folder-browser-loading">
                正在读取服务端目录列表…
              </div>
            ) : availableDirs.length === 0 ? (
              <div className="hg-modal-info-box" data-testid="folder-browser-empty-list">
                {executionMode === 'live'
                  ? '尚未从服务端读取可用目录列表（真实设备模式下不展示默认演示路径）。'
                  : '当前位置暂无可选目录。'}
              </div>
            ) : (
              availableDirs.map((dirPath) => {
                const isSelected = dirPath === selectedPath;
                return (
                  <button
                    key={dirPath}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    className={`hg-folder-tree-item ${isSelected ? 'is-selected' : ''}`}
                    onClick={() => setSelectedPath(dirPath)}
                    data-testid={`folder-item-${dirPath}`}
                  >
                    <span className="hg-folder-tree-main">
                      <HyperGlassIcon name="folder" size={18} />
                      <span className="hg-folder-tree-path">{dirPath}</span>
                    </span>
                    {isSelected ? (
                      <span className="hg-folder-tree-badge">当前目录</span>
                    ) : null}
                  </button>
                );
              })
            )}
          </div>

          {subfolderNotice ? (
            <div
              className={
                subfolderNoticeIsError ? 'hg-modal-danger-box' : 'hg-modal-info-box'
              }
              role="status"
              data-testid="folder-browser-subfolder-notice"
            >
              {subfolderNotice}
            </div>
          ) : null}

          <div className="hg-folder-new-row">
            <input
              type="text"
              className="hg-input hg-folder-new-input"
              aria-label="新建子目录名称"
              disabled={!selectedPath.trim() || creatingSubfolder}
              placeholder={
                selectedPath.trim()
                  ? '在当前路径下新建子目录名（如 2026_Archive）'
                  : '请先选择父级目录'
              }
              value={customSubfolder}
              onChange={(e) => setCustomSubfolder(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  void handleAddSubfolder();
                }
              }}
            />
            <button
              type="button"
              className="hg-btn"
              onClick={() => void handleAddSubfolder()}
              disabled={!selectedPath.trim() || !customSubfolder.trim() || creatingSubfolder}
            >
              <HyperGlassIcon name="folder-plus" size={15} />
              <span>{creatingSubfolder ? '正在创建…' : '新建子目录'}</span>
            </button>
          </div>
        </div>

        {/* Zone 3: Sticky Footer */}
        <div className="hg-modal-footer">
          <button
            type="button"
            className="hg-btn"
            onClick={handleCancel}
            data-testid="folder-browser-cancel"
          >
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={!selectedPath.trim()}
            onClick={handleConfirm}
            data-testid="folder-browser-confirm"
          >
            选择此目录
          </button>
        </div>
      </div>
    </div>
  );
};
