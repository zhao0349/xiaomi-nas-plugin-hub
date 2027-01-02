import React from 'react';
import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { FolderBrowserModal } from '../../../frontend/src/components/FolderBrowserModal';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { SegmentedControl } from '../../../frontend/src/components/SegmentedControl';
import { TransferRouteSummary } from '../../../frontend/src/components/TransferRouteSummary';
import { WorkbenchListState } from '../../../frontend/src/components/WorkbenchListState';
import type { AdaptivePickerOption } from '../../../frontend/src/lib/pickerState';
import type { useFormValidation } from '../../../frontend/src/lib/useFormValidation';
import { WebdavDownloadPicker } from './WebdavDownloadPicker';
import {
  setWebdavConnection,
  setWebdavDirection,
  setWebdavDirectoryPath,
  usesDav,
  WEBDAV_SCHEDULE_OPTIONS,
  type WebdavConnection,
  type WebdavDirection,
  type WebdavRouteSummary,
  type WebdavTaskFormState,
} from './webdavModels';

export type TaskFieldKey = 'name' | 'connection' | 'nasPath' | 'remotePath';

export interface WebdavTaskModalProps {
  isOpen: boolean;
  mutationBusy: boolean;
  loadingStatus: boolean;
  settingsLoaded: boolean;
  availableConnections: readonly WebdavConnection[];
  connectionPickerOptions: readonly AdaptivePickerOption<string>[];
  activeConnection: WebdavConnection | null;
  formState: WebdavTaskFormState;
  setFormState: React.Dispatch<React.SetStateAction<WebdavTaskFormState>>;
  remoteKind: 'directory' | 'file';
  setRemoteKind: React.Dispatch<React.SetStateAction<'directory' | 'file'>>;
  routeSummary: WebdavRouteSummary;
  folderPickerTarget: 'nas' | 'remote' | null;
  setFolderPickerTarget: React.Dispatch<React.SetStateAction<'nas' | 'remote' | null>>;
  downloadPickerOpen: boolean;
  setDownloadPickerOpen: React.Dispatch<React.SetStateAction<boolean>>;
  nasDirectories: readonly string[];
  remoteDirectories: readonly string[];
  loadingDirectories: boolean;
  dirLoadError: string | null;
  taskFormRef: React.RefObject<HTMLDivElement | null>;
  taskErrorId: string;
  taskValidation: ReturnType<typeof useFormValidation<TaskFieldKey>>;
  onClose: () => void;
  onSaveTask: (runNow?: boolean) => void;
  onBrowseDirectories: (target: 'nas' | 'remote', parentPath?: string) => void;
  onCreateSubfolder: (
    parentPath: string,
    name: string,
  ) => Promise<{ ok: boolean; error?: string; path?: string; directories?: string[] }>;
}

export const WebdavTaskModal: React.FC<WebdavTaskModalProps> = ({
  isOpen,
  mutationBusy,
  loadingStatus,
  settingsLoaded,
  availableConnections,
  connectionPickerOptions,
  activeConnection,
  formState,
  setFormState,
  remoteKind,
  setRemoteKind,
  routeSummary,
  folderPickerTarget,
  setFolderPickerTarget,
  downloadPickerOpen,
  setDownloadPickerOpen,
  nasDirectories,
  remoteDirectories,
  loadingDirectories,
  dirLoadError,
  taskFormRef,
  taskErrorId,
  taskValidation,
  onClose,
  onSaveTask,
  onBrowseDirectories,
  onCreateSubfolder,
}) => (
  <>
    {/* Parent Modal: WebDAV Backup Task Modal (§3.3 Nested Modal & Connection Reset Contract) */}
    <HyperGlassModal
      isOpen={isOpen}
      modalId="webdav-parent-task-modal"
      title="新建传输任务"
      subtitle="选择连接、传输方向和保存位置"
      size="wide"
      coveredByNestedModal={folderPickerTarget !== null || downloadPickerOpen}
      closeDisabled={mutationBusy}
      triggerElementId="webdav-open-task-modal-btn"
      backdropTestId="webdav-task-modal-overlay"
      dialogTestId="webdav-task-modal"
      closeAriaLabel="关闭新建任务弹窗"
      closeTestId="webdav-task-modal-close"
      onClose={onClose}
      footerError={taskValidation.activeError}
      footerErrorId={taskErrorId}
      footerErrorTestId="webdav-task-modal-error"
      footer={({ onRequestClose }) => (
        <>
          <button
            type="button"
            className="hg-btn"
            disabled={mutationBusy}
            onClick={onRequestClose}
            data-testid="webdav-task-cancel-btn"
          >
            取消
          </button>
          {formState.direction === 'download' && (
            <button
              type="button"
              className="hg-btn"
              disabled={mutationBusy}
              onClick={() => onSaveTask(true)}
              data-testid="webdav-task-save-run-btn"
            >
              保存并立即下载
            </button>
          )}
          <button
            type="button"
            className="hg-btn hg-btn-primary"
            disabled={mutationBusy}
            onClick={() => onSaveTask()}
            data-testid="webdav-task-save-btn"
          >
            保存任务
          </button>
        </>
      )}
    >
      <div ref={taskFormRef} className="hg-workbench-stack" style={{ gap: 14 }}>
        <div>
          <label className="hg-field-label" htmlFor="webdav-task-name-input">
            任务名称
          </label>
          <input
            id="webdav-task-name-input"
            type="text"
            className="hg-input"
            value={formState.name}
            {...taskValidation.getFieldAriaProps('name', { errorId: taskErrorId })}
            onChange={(e) => {
              taskValidation.clearFieldError('name');
              setFormState((prev) => ({ ...prev, name: e.target.value }));
            }}
            data-testid="webdav-task-name-input"
          />
        </div>

        {/* Category I SegmentedControl: Backup Direction */}
        <div>
          <span className="hg-field-label">备份方向</span>
          <SegmentedControl
            role="radiogroup"
            ariaLabel="备份方向"
            dataTestId="webdav-direction-segmented"
            layout="equal"
            wrapOnCompact
            value={formState.direction}
            onChange={(nextId) => {
              taskValidation.setFormError(null);
              if (nextId === 'upload' && remoteKind === 'file') {
                setRemoteKind('directory');
                setFormState((prev) => ({ ...prev, direction: 'upload', remotePath: '' }));
              } else {
                setFormState((prev) => setWebdavDirection(prev, nextId as WebdavDirection));
              }
            }}
            options={[
              ...(usesDav(activeConnection?.provider)
                ? [
                    {
                      id: 'upload',
                      label: 'NAS → 远程 · 上传',
                      testId: 'webdav-direction-upload',
                    },
                  ]
                : []),
              {
                id: 'download',
                label: '远程 → NAS · 下载',
                testId: 'webdav-direction-download',
              },
            ]}
          />
        </div>

        {/* Category III AdaptivePicker: Remote Connection (Name + Full URL) */}
        <WorkbenchListState
          isLoading={loadingStatus}
          isLoaded={settingsLoaded}
          isEmpty={availableConnections.length === 0}
          loadingText="正在读取远程 WebDAV 连接节点…"
          errorText="尚未获取到已配置的远程 WebDAV 连接节点，请刷新重试。"
          emptyText="当前暂无已配置的远程 WebDAV 连接节点，请先在主页面添加远程连接。"
          testId="webdav-live-no-connections-notice"
        />
        <AdaptivePicker
          label="远程连接"
          sheetTitle="选择远程 WebDAV 连接"
          variant="dual-line"
          options={connectionPickerOptions}
          value={formState.connectionId}
          {...taskValidation.getFieldAriaProps('connection', { errorId: taskErrorId })}
          onChange={(nextConnId) => {
            taskValidation.clearFieldError('connection');
            setFormState((prev) => setWebdavConnection(prev, nextConnId, availableConnections));
          }}
          testId="webdav-connection-picker"
        />

        {/* NAS Directory Selector Row */}
        <div>
          <label className="hg-field-label" htmlFor="webdav-nas-path-input">
            NAS 目录
          </label>
          <div className="hg-folder-new-row">
            <input
              id="webdav-nas-path-input"
              type="text"
              readOnly
              className="hg-input hg-tabular-nums"
              value={formState.nasPath}
              placeholder="请选择 NAS 目录"
              {...taskValidation.getFieldAriaProps('nasPath', { errorId: taskErrorId })}
              data-testid="webdav-nas-path-input"
            />
            <button
              id="webdav-select-nas-dir-btn"
              type="button"
              className="hg-btn"
              onClick={() => {
                setFolderPickerTarget('nas');
                onBrowseDirectories('nas');
              }}
              data-testid="webdav-select-nas-dir-btn"
            >
              选择目录…
            </button>
          </div>
        </div>

        {/* Remote Directory Selector Row (Reset on connection switch) */}
        <div>
          <label className="hg-field-label" htmlFor="webdav-remote-path-input">
            {formState.direction === 'download' ? '远程文件或目录' : '远程目录'} (
            {activeConnection ? activeConnection.name : '待连接远程节点'})
          </label>
          <div className="hg-folder-new-row">
            <input
              id="webdav-remote-path-input"
              type="text"
              className="hg-input hg-tabular-nums"
              value={formState.remotePath}
              {...taskValidation.getFieldAriaProps('remotePath', { errorId: taskErrorId })}
              onChange={(e) => {
                setRemoteKind('directory');
                taskValidation.clearFieldError('remotePath');
                setFormState((prev) => ({ ...prev, remotePath: e.target.value }));
              }}
              placeholder={formState.remotePlaceholder}
              data-testid="webdav-remote-path-input"
            />
            <button
              id="webdav-select-remote-dir-btn"
              type="button"
              className="hg-btn"
              disabled={!activeConnection}
              onClick={() => {
                if (activeConnection && formState.direction === 'download') {
                  setDownloadPickerOpen(true);
                } else if (activeConnection) {
                  setFolderPickerTarget('remote');
                  onBrowseDirectories('remote', '/');
                }
              }}
              data-testid="webdav-select-remote-dir-btn"
            >
              {formState.direction === 'download' ? '浏览文件…' : '选择目录…'}
            </button>
          </div>
        </div>

        {/* Category II AdaptivePicker: Schedule Frequency */}
        <AdaptivePicker
          label="计划频率"
          sheetTitle="选择计划频率"
          variant="wheel"
          options={WEBDAV_SCHEDULE_OPTIONS}
          value={formState.schedule}
          onChange={(nextSchedule) =>
            setFormState((prev) => ({ ...prev, schedule: nextSchedule }))
          }
          testId="webdav-schedule-picker"
        />

        {/* Live Route Summary Box (§3.3) */}
        <TransferRouteSummary
          headerLabel="同步方向"
          sourceLabel="来源 (Source)"
          destinationLabel="目的地 (Destination)"
          directionLabel={routeSummary.directionLabel}
          source={routeSummary.source}
          destination={routeSummary.destination}
          sourcePending={routeSummary.source === '待选择'}
          destinationPending={routeSummary.destination === '待选择'}
          statusHint={
            !activeConnection
              ? '请先配置并选择远程连接'
              : !formState.nasPath.trim()
                ? '请先选择 NAS 目录'
                : !formState.remotePath.trim()
                  ? formState.remotePlaceholder || '请先选择或填写远程目录'
                  : null
          }
          testId="webdav-route-summary"
          directionTestId="webdav-summary-direction"
          sourceTestId="webdav-summary-source"
          destinationTestId="webdav-summary-destination"
        />
      </div>
    </HyperGlassModal>

    {downloadPickerOpen && activeConnection && (
      <WebdavDownloadPicker
        connection={activeConnection}
        onClose={() => setDownloadPickerOpen(false)}
        onChoose={(path, kind) => {
          taskValidation.clearFieldError('remotePath');
          if (kind === 'file' && !formState.name.trim()) {
            taskValidation.clearFieldError('name');
          }
          setFormState((prev) => ({
            ...prev,
            remotePath: path,
            name:
              kind === 'file' && !prev.name.trim()
                ? path.slice(path.lastIndexOf('/') + 1)
                : prev.name,
          }));
          setRemoteKind(kind);
          setDownloadPickerOpen(false);
        }}
      />
    )}

    {/* Child Modal: Nested FolderBrowserModal on top of WebDAV Task Modal */}
    {isOpen &&
    folderPickerTarget !== null &&
    (folderPickerTarget === 'nas' || activeConnection !== null) ? (
      <FolderBrowserModal
        key={folderPickerTarget === 'remote' ? activeConnection?.id : 'nas'}
        modalId="webdav-nested-folder-browser"
        title={
          folderPickerTarget === 'nas'
            ? '选择 NAS 目录'
            : `选择「${activeConnection?.name ?? '远程连接'}」目录`
        }
        storageLabel={
          folderPickerTarget === 'nas'
            ? '小米 NAS 本地存储池'
            : `${activeConnection?.name ?? '远程连接'} (${activeConnection?.url ?? ''})`
        }
        directories={folderPickerTarget === 'nas' ? nasDirectories : remoteDirectories}
        initialPath={
          folderPickerTarget === 'nas'
            ? formState.nasPath
            : formState.remotePath || activeConnection?.directories[0] || '/'
        }
        rootPath={folderPickerTarget === 'remote' ? '/' : undefined}
        triggerElementId={
          folderPickerTarget === 'nas'
            ? 'webdav-select-nas-dir-btn'
            : 'webdav-select-remote-dir-btn'
        }
        isTopModal={true}
        loadingDirectories={loadingDirectories}
        loadError={dirLoadError}
        onBrowseDirectory={(dir) => onBrowseDirectories(folderPickerTarget, dir)}
        onCreateSubfolder={onCreateSubfolder}
        onCancel={() => setFolderPickerTarget(null)}
        onConfirm={(selectedPath) => {
          const target = folderPickerTarget;
          setFolderPickerTarget(null);
          taskValidation.clearFieldError(target === 'nas' ? 'nasPath' : 'remotePath');
          if (target === 'remote') {
            setRemoteKind('directory');
          }
          setFormState((prev) => setWebdavDirectoryPath(prev, target, selectedPath));
        }}
      />
    ) : null}
  </>
);
