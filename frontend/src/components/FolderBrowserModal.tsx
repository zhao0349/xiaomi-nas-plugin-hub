import React, { useEffect, useState } from 'react';
import { HyperGlassIcon } from './HyperGlassIcon';

export interface FolderBrowserModalProps {
  modalId: string;
  title: string;
  storageLabel: string;
  directories: readonly string[];
  initialPath: string;
  triggerElementId?: string;
  isTopModal?: boolean;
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
  onCancel,
  onConfirm,
}) => {
  const [selectedPath, setSelectedPath] = useState<string>(
    initialPath.trim() || directories[0] || '/MiShare',
  );
  const [customSubfolder, setCustomSubfolder] = useState<string>('');
  const [availableDirs, setAvailableDirs] = useState<string[]>(() => [...directories]);

  useEffect(() => {
    setAvailableDirs([...directories]);
    setSelectedPath(initialPath.trim() || directories[0] || '/MiShare');
  }, [directories, initialPath]);

  const restoreTriggerFocus = () => {
    if (!triggerElementId || typeof document === 'undefined') {
      return;
    }
    window.requestAnimationFrame(() => {
      const el = document.getElementById(triggerElementId);
      if (el && typeof el.focus === 'function') {
        el.focus();
      }
    });
  };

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

  useEffect(() => {
    if (!isTopModal) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        handleCancel();
      }
    };
    window.addEventListener('keydown', handleKeyDown, true);
    return () => window.removeEventListener('keydown', handleKeyDown, true);
  }, [isTopModal, triggerElementId]);

  const handleAddSubfolder = () => {
    const cleaned = customSubfolder.trim().replace(/^\/+|\/+$/g, '');
    if (!cleaned) {
      return;
    }
    const base = selectedPath.replace(/\/+$/, '') || '';
    const nextPath = `${base}/${cleaned}`;
    if (!availableDirs.includes(nextPath)) {
      setAvailableDirs((prev) => [...prev, nextPath]);
    }
    setSelectedPath(nextPath);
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
              {selectedPath}
            </code>
          </div>

          <div className="hg-folder-tree-list" role="listbox" aria-label={title}>
            {availableDirs.map((dirPath) => {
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
            })}
          </div>

          <div className="hg-folder-new-row">
            <input
              type="text"
              className="hg-input hg-folder-new-input"
              placeholder="在当前路径下新建子目录名（如 2026_Archive）"
              value={customSubfolder}
              onChange={(e) => setCustomSubfolder(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  e.preventDefault();
                  handleAddSubfolder();
                }
              }}
            />
            <button
              type="button"
              className="hg-btn"
              onClick={handleAddSubfolder}
              disabled={!customSubfolder.trim()}
            >
              <HyperGlassIcon name="folder-plus" size={15} />
              <span>新建子目录</span>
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
