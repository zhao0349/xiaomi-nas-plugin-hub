import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  deriveImmediateChildDirectories,
  getParentDirectoryPath,
  inferStorageRootPath,
  normalizeDirectoryPath,
  parseDirectoryBreadcrumbs,
} from '../lib/folderBrowserState';
import {
  resolveCreateSubfolderAttempt,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';
import { HyperGlassIcon } from './HyperGlassIcon';
import { HyperGlassModal } from './HyperGlassModal';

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
  rootPath?: string;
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
  rootPath,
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
  const [availableDirs, setAvailableDirs] = useState<string[]>(() => [...directories]);
  const [currentDir, setCurrentDir] = useState<string>(() => {
    const cleanInit = normalizeDirectoryPath(initialPath);
    if (cleanInit) {
      return cleanInit;
    }
    const inferredRoot = inferStorageRootPath(directories, initialPath, rootPath);
    if (inferredRoot) {
      return inferredRoot;
    }
    return directories[0] ? normalizeDirectoryPath(directories[0]) : '';
  });
  const [customSubfolder, setCustomSubfolder] = useState<string>('');
  const [subfolderNotice, setSubfolderNotice] = useState<string | null>(null);
  const [subfolderNoticeIsError, setSubfolderNoticeIsError] = useState<boolean>(false);
  const [creatingSubfolder, setCreatingSubfolder] = useState<boolean>(false);
  const initialBrowseTriggeredRef = useRef<boolean>(false);

  useEffect(() => {
    setAvailableDirs([...directories]);
    setCurrentDir((prev) => {
      if (prev.trim()) {
        return prev;
      }
      const cleanInit = normalizeDirectoryPath(initialPath);
      if (cleanInit) {
        return cleanInit;
      }
      const inferredRoot = inferStorageRootPath(directories, initialPath, rootPath);
      if (inferredRoot) {
        return inferredRoot;
      }
      return directories[0] ? normalizeDirectoryPath(directories[0]) : '';
    });
  }, [directories, initialPath, rootPath]);

  useEffect(() => {
    if (
      initialBrowseTriggeredRef.current ||
      executionMode !== 'live' ||
      !onBrowseDirectory ||
      !currentDir
    ) {
      return;
    }
    initialBrowseTriggeredRef.current = true;
    void onBrowseDirectory(currentDir);
  }, [currentDir, executionMode, onBrowseDirectory]);

  const resolvedRoot = useMemo(
    () => inferStorageRootPath(availableDirs, currentDir || initialPath, rootPath),
    [availableDirs, currentDir, initialPath, rootPath],
  );

  const breadcrumbs = useMemo(
    () => parseDirectoryBreadcrumbs(currentDir, resolvedRoot),
    [currentDir, resolvedRoot],
  );

  const parentDir = useMemo(
    () => getParentDirectoryPath(currentDir, resolvedRoot),
    [currentDir, resolvedRoot],
  );

  const immediateChildren = useMemo(
    () => deriveImmediateChildDirectories(currentDir, availableDirs),
    [availableDirs, currentDir],
  );

  const handleNavigateToDirectory = async (targetPath: string) => {
    const normalized = normalizeDirectoryPath(targetPath);
    if (!normalized) {
      return;
    }
    setCurrentDir(normalized);
    setSubfolderNotice(null);
    setSubfolderNoticeIsError(false);
    if (onBrowseDirectory) {
      await onBrowseDirectory(normalized);
    }
  };

  const handleAddSubfolder = async () => {
    if (executionMode === 'live' && onCreateSubfolder) {
      if (!customSubfolder || !customSubfolder.trim()) {
        return;
      }
      if (!currentDir.trim()) {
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
        const res = await onCreateSubfolder(currentDir, customSubfolder);
        if (!res.ok || !res.path) {
          setSubfolderNotice(res.error || '新建子目录失败');
          setSubfolderNoticeIsError(true);
          return;
        }
        const nextList =
          Array.isArray(res.directories) && res.directories.length > 0
            ? res.directories.includes(res.path)
              ? res.directories
              : [...res.directories, res.path]
            : availableDirs.includes(res.path)
              ? availableDirs
              : [...availableDirs, res.path];
        setAvailableDirs(nextList);
        setCurrentDir(res.path);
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
      currentPath: currentDir,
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
    setCurrentDir(attempt.selectedPath);
    setCustomSubfolder('');
  };

  return (
    <HyperGlassModal
      isOpen={isTopModal}
      modalId={modalId}
      title={title}
      subtitle={`存储位置：${storageLabel}`}
      nested
      size="wide"
      triggerElementId={triggerElementId}
      backdropTestId="folder-browser-overlay"
      dialogTestId="folder-browser-dialog"
      closeAriaLabel="关闭目录选择器"
      closeTestId="folder-browser-close"
      onClose={onCancel}
      footer={({ onRequestClose, restoreTriggerFocus }) => (
        <>
          <button
            type="button"
            className="hg-btn"
            onClick={onRequestClose}
            data-testid="folder-browser-cancel"
          >
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={!currentDir.trim()}
            onClick={() => {
              if (!currentDir.trim()) {
                return;
              }
              onConfirm(currentDir);
              restoreTriggerFocus();
            }}
            data-testid="folder-browser-confirm"
          >
            选择当前目录
          </button>
        </>
      )}
    >
      {/* Navigation Breadcrumbs + Parent Button (Hidden at Root) */}
      <div className="hg-folder-nav-row">
        <nav
          className="hg-folder-breadcrumbs"
          aria-label="目录面包屑导航"
          data-testid="folder-browser-breadcrumbs"
        >
          {breadcrumbs.map((crumb, index) => {
            const isLast = index === breadcrumbs.length - 1;
            return (
              <React.Fragment key={crumb.path}>
                {index > 0 ? (
                  <span className="hg-folder-crumb-sep" aria-hidden="true">
                    /
                  </span>
                ) : null}
                <button
                  type="button"
                  className={`hg-folder-crumb ${isLast ? 'is-current' : ''}`}
                  aria-current={isLast ? 'page' : undefined}
                  disabled={loadingDirectories}
                  onClick={() => void handleNavigateToDirectory(crumb.path)}
                  title={crumb.path}
                  data-testid={`folder-crumb-${index}`}
                >
                  {crumb.label}
                </button>
              </React.Fragment>
            );
          })}
        </nav>

        {parentDir !== null ? (
          <button
            type="button"
            className="hg-btn hg-btn-sm"
            disabled={loadingDirectories}
            onClick={() => void handleNavigateToDirectory(parentDir)}
            data-testid="folder-browser-up-btn"
          >
            <HyperGlassIcon name="arrow-left" size={14} />
            <span>↑ 上一级</span>
          </button>
        ) : null}
      </div>

      <div className="hg-folder-current-bar">
        <span className="hg-folder-current-label">当前目录</span>
        <code className="hg-folder-current-code" data-testid="folder-browser-selected-path">
          {currentDir.trim() ? currentDir : '未选择目录'}
        </code>
        {onBrowseDirectory && currentDir.trim() ? (
          <button
            type="button"
            className="hg-btn hg-btn-sm hg-btn-ghost"
            disabled={loadingDirectories}
            onClick={() => void onBrowseDirectory(currentDir)}
            data-testid="folder-browser-refresh-btn"
          >
            <HyperGlassIcon name="refresh" size={13} className={loadingDirectories ? 'hg-spin' : ''} />
            <span>刷新</span>
          </button>
        ) : null}
      </div>

      {loadError ? (
        <div className="hg-modal-danger-box" role="alert" data-testid="folder-browser-load-error">
          {loadError}
        </div>
      ) : null}

      <div className="hg-folder-tree-list" role="listbox" aria-label={title}>
        {loadingDirectories && immediateChildren.length === 0 ? (
          <div className="hg-modal-info-box" data-testid="folder-browser-loading">
            正在读取当前目录子文件夹…
          </div>
        ) : immediateChildren.length === 0 ? (
          <div className="hg-modal-info-box" data-testid="folder-browser-empty-list">
            {executionMode === 'live' && availableDirs.length === 0
              ? '尚未从服务端读取可用目录列表（真实设备模式下不展示默认演示路径）。'
              : '当前目录下暂无子文件夹（可直接点击下方“选择当前目录”使用，或在下方新建子目录）。'}
          </div>
        ) : (
          immediateChildren.map((child) => (
            <button
              key={child.path}
              type="button"
              role="option"
              aria-selected={false}
              className="hg-folder-tree-item"
              title={child.path}
              onClick={() => void handleNavigateToDirectory(child.path)}
              data-testid={`folder-item-${child.path}`}
            >
              <span className="hg-folder-tree-main">
                <HyperGlassIcon name="folder" size={18} />
                <span className="hg-folder-tree-path">{child.name}</span>
              </span>
              <HyperGlassIcon name="chevron-right" size={14} />
            </button>
          ))
        )}
      </div>

      {subfolderNotice ? (
        <div
          className={subfolderNoticeIsError ? 'hg-modal-danger-box' : 'hg-modal-info-box'}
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
          disabled={!currentDir.trim() || creatingSubfolder}
          placeholder={
            currentDir.trim()
              ? '在当前目录下新建子目录（如 2026_Archive）'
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
          disabled={!currentDir.trim() || !customSubfolder.trim() || creatingSubfolder}
        >
          <HyperGlassIcon name="folder-plus" size={15} />
          <span>{creatingSubfolder ? '正在创建…' : '新建子目录'}</span>
        </button>
      </div>
    </HyperGlassModal>
  );
};
