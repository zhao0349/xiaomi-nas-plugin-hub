import React, { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react';
import {
  deriveImmediateChildDirectories,
  getParentDirectoryPath,
  inferStorageRootPath,
  normalizeDirectoryPath,
  parseDirectoryBreadcrumbs,
} from '../lib/folderBrowserState';
import {
  formatBackendUnavailableMessage,
  validateCreateSubfolderInput,
} from '../lib/pluginWorkbenches';
import { HyperGlassIcon } from './HyperGlassIcon';
import { HyperGlassModal } from './HyperGlassModal';
import { SrOnly } from './SrOnly';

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
  const subfolderErrorId = useId();
  const [customSubfolder, setCustomSubfolder] = useState<string>('');
  const [subfolderNotice, setSubfolderNotice] = useState<string | null>(null);
  const [subfolderNoticeIsError, setSubfolderNoticeIsError] = useState<boolean>(false);
  const [creatingSubfolder, setCreatingSubfolder] = useState<boolean>(false);
  const [pathCopied, setPathCopied] = useState<boolean>(false);
  const initialBrowseTriggeredRef = useRef<boolean>(false);
  const copyTimerRef = useRef<number | null>(null);
  const copyBtnRef = useRef<HTMLButtonElement | null>(null);
  const directoryListRef = useRef<HTMLDivElement | null>(null);
  const currentDirRef = useRef<string>(currentDir);
  currentDirRef.current = currentDir;
  const mountedRef = useRef<boolean>(true);

  const clearCopyFeedback = useCallback(() => {
    if (copyTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = null;
    }
    setPathCopied(false);
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (copyTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    clearCopyFeedback();
  }, [currentDir, clearCopyFeedback]);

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
      !onBrowseDirectory ||
      !currentDir
    ) {
      return;
    }
    initialBrowseTriggeredRef.current = true;
    void onBrowseDirectory(currentDir);
  }, [currentDir, onBrowseDirectory]);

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

  const siblingNames = useMemo(
    () => immediateChildren.map((child) => child.name),
    [immediateChildren],
  );

  const inputValidation = useMemo(
    () => validateCreateSubfolderInput(currentDir, customSubfolder, siblingNames),
    [currentDir, customSubfolder, siblingNames],
  );

  const liveInputError =
    customSubfolder.length > 0 && !inputValidation.valid && inputValidation.isLiveError
      ? inputValidation.error
      : null;

  const activeNotice = liveInputError ?? subfolderNotice;
  const activeNoticeIsError = liveInputError !== null ? true : subfolderNoticeIsError;

  const hasSubfolderError = activeNoticeIsError && Boolean(activeNotice);

  const navigateFromButton = (event: React.MouseEvent<HTMLButtonElement>, path: string) => {
    // Navigation removes the activated child (or turns a breadcrumb into text).
    // Keep keyboard/AT focus on the stable directory group while its list reloads.
    if (event.detail === 0) directoryListRef.current?.focus({ preventScroll: true });
    void handleNavigateToDirectory(path);
  };

  const handleNavigateToDirectory = async (targetPath: string) => {
    const normalized = normalizeDirectoryPath(targetPath);
    if (!normalized) {
      return;
    }
    clearCopyFeedback();
    setCurrentDir(normalized);
    setSubfolderNotice(null);
    setSubfolderNoticeIsError(false);
    if (onBrowseDirectory) {
      await onBrowseDirectory(normalized);
    }
  };

  const handleCopyPath = async () => {
    const targetPath = currentDir;
    if (!targetPath.trim() || pathCopied) {
      return;
    }
    let copied = false;
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(targetPath);
        copied = true;
      }
    } catch {
      copied = false;
    }
    if (!copied && typeof document !== 'undefined') {
      const rootNode = copyBtnRef.current?.getRootNode?.() as
        | (Document | ShadowRoot)
        | undefined;
      const prevFocused =
        ((rootNode && 'activeElement' in rootNode ? rootNode.activeElement : null) ??
          document.activeElement) as HTMLElement | null;
      const fallbackInput = document.createElement('textarea');
      fallbackInput.value = targetPath;
      fallbackInput.setAttribute('readonly', '');
      fallbackInput.style.position = 'fixed';
      fallbackInput.style.top = '-9999px';
      fallbackInput.style.left = '-9999px';
      try {
        document.body.appendChild(fallbackInput);
        fallbackInput.select();
        copied = typeof document.execCommand === 'function' && document.execCommand('copy');
      } catch {
        copied = false;
      } finally {
        if (fallbackInput.parentNode) {
          fallbackInput.parentNode.removeChild(fallbackInput);
        }
        if (prevFocused && prevFocused.isConnected && typeof prevFocused.focus === 'function') {
          prevFocused.focus({ preventScroll: true });
        }
      }
    }
    if (!mountedRef.current || currentDirRef.current !== targetPath) {
      return;
    }
    if (copied) {
      if (copyTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = null;
      }
      setPathCopied(true);
      if (typeof window !== 'undefined') {
        copyTimerRef.current = window.setTimeout(() => {
          copyTimerRef.current = null;
          if (mountedRef.current) {
            setPathCopied(false);
          }
        }, 2000);
      }
    } else {
      setSubfolderNotice(`当前环境不支持一键写入剪贴板，请手动复制路径：${targetPath}`);
      setSubfolderNoticeIsError(false);
    }
  };

  const handleAddSubfolder = async () => {
    const parentPath = currentDir;
    const check = validateCreateSubfolderInput(parentPath, customSubfolder, siblingNames);
    if (!check.valid || !check.nextPath) {
      setSubfolderNotice(check.error);
      setSubfolderNoticeIsError(Boolean(check.error));
      return;
    }
    if (!onCreateSubfolder) {
      setSubfolderNotice(formatBackendUnavailableMessage(`新建子目录「${check.nextPath}」`));
      setSubfolderNoticeIsError(true);
      return;
    }
    setCreatingSubfolder(true);
    setSubfolderNotice(null);
    setSubfolderNoticeIsError(false);
    try {
      const res = await onCreateSubfolder(parentPath, customSubfolder);
      if (!res.ok || !res.path) {
        setSubfolderNotice(res.error || '新建子目录失败');
        setSubfolderNoticeIsError(true);
        return;
      }
      const newPath = res.path;
      setAvailableDirs((prev) => {
        const merged = new Set(prev);
        if (Array.isArray(res.directories)) {
          for (const dir of res.directories) {
            if (typeof dir === 'string' && dir.trim()) {
              merged.add(dir);
            }
          }
        }
        merged.add(newPath);
        return Array.from(merged);
      });
      setCustomSubfolder('');
      setSubfolderNotice(`已创建子目录：${res.path}`);
      setSubfolderNoticeIsError(false);
      if (onBrowseDirectory) {
        try {
          await onBrowseDirectory(parentPath);
        } catch {
          // 刷新失败由父级 loadError 呈现，不覆盖“已创建子目录”提示
        }
      }
    } catch (err) {
      setSubfolderNotice(err instanceof Error && err.message ? err.message : '新建子目录请求失败');
      setSubfolderNoticeIsError(true);
    } finally {
      setCreatingSubfolder(false);
    }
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
      closeDisabled={creatingSubfolder}
      onClose={onCancel}
      footer={({ onRequestClose, restoreTriggerFocus }) => (
        <>
          <button
            type="button"
            className="hg-btn"
            disabled={creatingSubfolder}
            onClick={onRequestClose}
            data-testid="folder-browser-cancel"
          >
            取消
          </button>
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={!currentDir.trim() || creatingSubfolder || loadingDirectories}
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
      {/* Navigation Breadcrumbs */}
      <div className="hg-folder-nav-row">
        <nav
          className="hg-folder-breadcrumbs"
          aria-label="目录面包屑导航"
          data-testid="folder-browser-breadcrumbs"
        >
          {breadcrumbs.length === 0 ? (
            <span className="hg-folder-empty-path" data-testid="folder-browser-empty-path">
              未选择目录
            </span>
          ) : (
            breadcrumbs.map((crumb, index) => {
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
                    disabled={loadingDirectories || creatingSubfolder}
                    onClick={event => navigateFromButton(event, crumb.path)}
                    title={crumb.path}
                    data-testid={`folder-crumb-${index}`}
                  >
                    {crumb.label}
                  </button>
                </React.Fragment>
              );
            })
          )}
        </nav>
      </div>

      {/* Directory Action Toolbar */}
      <div
        className="hg-folder-action-bar"
        role="toolbar"
        aria-label="目录操作"
        data-testid="folder-browser-action-bar"
      >
        <button
          type="button"
          className="hg-btn hg-btn-sm hg-folder-action-btn"
          disabled={parentDir === null || loadingDirectories || creatingSubfolder}
          aria-label="上一级"
          title={parentDir === null ? '已在根目录' : '上一级'}
          onClick={event => {
            if (parentDir !== null) {
              navigateFromButton(event, parentDir);
            }
          }}
          data-testid="folder-browser-up-btn"
        >
          <HyperGlassIcon name="arrow-up" size={14} />
          <span className="hg-folder-btn-label">上一级</span>
        </button>

        <button
          type="button"
          className="hg-btn hg-btn-sm hg-folder-action-btn"
          disabled={!onBrowseDirectory || loadingDirectories || creatingSubfolder}
          aria-label="刷新当前目录"
          title="刷新"
          onClick={() => {
            if (onBrowseDirectory) {
              void onBrowseDirectory(currentDir);
            }
          }}
          data-testid="folder-browser-refresh-btn"
        >
          <HyperGlassIcon name="refresh" size={14} className={loadingDirectories ? 'hg-spin' : ''} />
          <span className="hg-folder-btn-label">刷新</span>
        </button>

        <button
          ref={copyBtnRef}
          type="button"
          className={`hg-btn hg-btn-sm hg-folder-action-btn hg-folder-copy-btn${pathCopied ? ' is-copied' : ''}`}
          disabled={!currentDir.trim()}
          title={pathCopied ? '已复制' : '复制路径'}
          data-copied={pathCopied ? 'true' : 'false'}
          onClick={() => void handleCopyPath()}
          data-testid="folder-browser-copy-btn"
        >
          <HyperGlassIcon name={pathCopied ? 'check' : 'copy'} size={14} />
          <span className="hg-folder-btn-label">{pathCopied ? '已复制' : '复制路径'}</span>
          <SrOnly>{pathCopied ? '，当前目录路径' : '（当前目录）'}</SrOnly>
        </button>
      </div>

      {loadError ? (
        <div
          className="hg-modal-danger-box hg-folder-load-error"
          role="alert"
          data-testid="folder-browser-load-error"
        >
          {loadError}
        </div>
      ) : null}

      <div className="hg-folder-tree-list" ref={directoryListRef} role="group" tabIndex={-1}
        aria-label={`${title}：${currentDir || '未选择目录'} 的子目录`} aria-busy={loadingDirectories}>
        {loadingDirectories && immediateChildren.length === 0 ? (
          <div className="hg-modal-info-box" data-testid="folder-browser-loading">
            正在读取当前目录子文件夹…
          </div>
        ) : immediateChildren.length === 0 ? (
          <div className="hg-modal-info-box" data-testid="folder-browser-empty-list">
            {availableDirs.length === 0
              ? '尚未从服务端读取可用目录列表，请点击“刷新”重试。'
              : '当前目录下暂无子文件夹（可直接点击下方“选择当前目录”使用，或在下方新建子目录）。'}
          </div>
        ) : (
          immediateChildren.map((child) => (
            <button
              key={child.path}
              type="button"
              disabled={loadingDirectories || creatingSubfolder}
              className="hg-folder-tree-item"
              title={child.path}
              onClick={event => navigateFromButton(event, child.path)}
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

      <div className="hg-folder-new-row">
        <input
          type="text"
          className="hg-input hg-folder-new-input"
          aria-label="新建子目录名称"
          aria-invalid={hasSubfolderError}
          aria-describedby={hasSubfolderError ? subfolderErrorId : undefined}
          disabled={!currentDir.trim() || creatingSubfolder}
          placeholder={
            currentDir.trim()
              ? '在当前目录下新建子目录（如 2026_Archive）'
              : '请先选择父级目录'
          }
          value={customSubfolder}
          onChange={(e) => {
            setCustomSubfolder(e.target.value);
            if (subfolderNotice !== null) {
              setSubfolderNotice(null);
              setSubfolderNoticeIsError(false);
            }
          }}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault();
              void handleAddSubfolder();
            }
          }}
        />
        <button
          type="button"
          className="hg-btn hg-folder-create-btn"
          aria-label={creatingSubfolder ? '正在创建子目录' : '新建子目录'}
          title={creatingSubfolder ? '正在创建…' : '新建子目录'}
          onClick={() => void handleAddSubfolder()}
          disabled={!currentDir.trim() || !customSubfolder.trim() || Boolean(liveInputError) || creatingSubfolder}
          data-testid="folder-browser-create-btn"
        >
          <HyperGlassIcon
            name={creatingSubfolder ? 'spinner' : 'folder-plus'}
            size={15}
            className={creatingSubfolder ? 'hg-spin' : ''}
          />
          <span className="hg-folder-btn-label">{creatingSubfolder ? '正在创建…' : '新建子目录'}</span>
        </button>
      </div>

      {activeNotice ? (
        <div
          className={activeNoticeIsError ? 'hg-modal-danger-box' : 'hg-modal-info-box'}
          id={hasSubfolderError ? subfolderErrorId : undefined}
          role={activeNoticeIsError ? 'alert' : 'status'}
          data-testid="folder-browser-subfolder-notice"
        >
          {activeNotice}
        </div>
      ) : null}
    </HyperGlassModal>
  );
};
