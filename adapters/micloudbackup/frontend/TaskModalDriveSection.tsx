import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { SegmentedControl } from '../../../frontend/src/components/SegmentedControl';
import { navigateRadioCards } from '../../../frontend/src/lib/pickerState';
import { DRIVE_SYNC_MODE_OPTIONS } from './taskModalOptions';
import {
  driveSyncModeDesc,
  driveSyncModeLabel,
  type MiCloudDriveScope,
} from './types';
import type { TaskModalController } from './useTaskModalController';

export function TaskModalDriveScopeSection({ ctrl }: { ctrl: TaskModalController }) {
  const {
    accountId,
    driveScope,
    setDriveScope,
    selectedDriveFolderIds,
    setSelectedDriveFolderIds,
    includeDriveRootFiles,
    setIncludeDriveRootFiles,
    driveSyncMode,
    setDriveSyncMode,
    driveFolders,
    driveRootFileCount,
    driveFoldersLoading,
    driveFoldersError,
    driveFolderSearch,
    setDriveFolderSearch,
    visibleDriveFolders,
    loadDriveFolders,
  } = ctrl;

  return (
            <>
              <div className="mcb-album-box" data-testid="mcb-drive-scope-box">
                <div className="mcb-field-row" style={{ justifyContent: 'space-between' }}>
                  <span className="mcb-field-label">云盘备份范围</span>
                  <SegmentedControl
                    options={[
                      { id: 'all', label: '全盘备份' },
                      { id: 'selected', label: '指定顶层文件夹' },
                    ]}
                    value={driveScope}
                    onChange={(next) => setDriveScope(next as MiCloudDriveScope)}
                    ariaLabel="选择云盘备份范围"
                  />
                </div>
                {driveScope === 'all' ? (
                  <p className="mcb-field-hint">
                    按云盘原始目录树无损备份全部普通文件和文件夹（自动排除私密文件夹与回收站）。
                    {driveRootFileCount !== null ? `当前云盘根目录共有 ${driveFolders.length} 个文件夹、${driveRootFileCount} 个散落文件。` : ''}
                  </p>
                ) : (
                  <div className="mcb-form-stack" style={{ gap: 8 }}>
                    <div className="mcb-field-row" style={{ justifyContent: 'space-between' }}>
                      <input
                        type="text"
                        className="hg-input mcb-grow"
                        value={driveFolderSearch}
                        onChange={(e) => setDriveFolderSearch(e.target.value)}
                        aria-label="筛选顶层文件夹"
                        placeholder="筛选顶层文件夹…"
                      />
                      <div className="mcb-field-row">
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => void loadDriveFolders(accountId, true)}
                          disabled={driveFoldersLoading || !accountId}
                        >
                          {driveFoldersLoading ? '刷新中…' : '刷新目录'}
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => setSelectedDriveFolderIds(visibleDriveFolders.map((f) => f.folderId))}
                        >
                          全选可见
                        </button>
                        <button
                          type="button"
                          className="hg-btn hg-btn-sm"
                          onClick={() => setSelectedDriveFolderIds([])}
                        >
                          清空
                        </button>
                      </div>
                    </div>
                    {driveFoldersError ? <p className="mcb-field-error" role="alert">{driveFoldersError}</p> : null}
                    <div className="mcb-album-list">
                      {visibleDriveFolders.length === 0 ? (
                        <p className="mcb-field-hint">
                          {driveFoldersLoading ? '正在读取云盘顶层文件夹…' : '当前云盘暂无匹配的顶层文件夹'}
                        </p>
                      ) : (
                        visibleDriveFolders.map((folder) => {
                          const checked = selectedDriveFolderIds.includes(folder.folderId);
                          return (
                            <div key={folder.folderId} className="mcb-album-item">
                              <HyperGlassCheckbox
                                checked={checked}
                                onChange={(v) =>
                                  setSelectedDriveFolderIds((prev) =>
                                    v
                                      ? Array.from(new Set([...prev, folder.folderId]))
                                      : prev.filter((id) => id !== folder.folderId),
                                  )
                                }
                                label={folder.name}
                                testId={`mcb-drive-folder-${folder.folderId}`}
                              />
                            </div>
                          );
                        })
                      )}
                    </div>
                    <HyperGlassCheckbox
                      checked={includeDriveRootFiles}
                      onChange={setIncludeDriveRootFiles}
                      label={`包含云盘根目录散落文件${driveRootFileCount !== null ? `（当前 ${driveRootFileCount} 个）` : ''}`}
                      testId="mcb-drive-root-files-checkbox"
                    />
                  </div>
                )}
              </div>

              <div className="mcb-field" data-testid="mcb-drive-mode-box">
                <span className="mcb-field-label">同步模式（三种模式均绝不因云端删除而删除 NAS 本地文件）</span>
                <div className="mcb-mode-cards" role="radiogroup" aria-label="选择云盘同步模式" onKeyDown={navigateRadioCards}>
                  {DRIVE_SYNC_MODE_OPTIONS.map((opt) => {
                    const active = driveSyncMode === opt.value;
                    return (
                      <button
                        key={opt.value}
                        type="button"
                        role="radio"
                        aria-checked={active}
                        tabIndex={active ? 0 : -1}
                        className={`mcb-mode-card${active ? ' is-active' : ''}`}
                        onClick={() => setDriveSyncMode(opt.value)}
                        data-testid={`mcb-drive-mode-${opt.value}`}
                      >
                        <span className="mcb-mode-card-head">
                          {driveSyncModeLabel(opt.value)}
                          {opt.recommended ? <span className="mcb-badge mcb-badge-drive">推荐</span> : null}
                        </span>
                        <span className="mcb-mode-card-desc">{driveSyncModeDesc(opt.value)}</span>
                      </button>
                    );
                  })}
                </div>
              </div>
            </>
  );
}

export function TaskModalDriveAdvancedSection({ ctrl }: { ctrl: TaskModalController }) {
  const { realtimeEnabled, setRealtimeEnabled, enabled } = ctrl;

  return (
            <div className="mcb-field">
              <HyperGlassCheckbox
                checked={realtimeEnabled}
                onChange={setRealtimeEnabled}
                label="开启实时事件触发（云端云盘变化后约 60 秒自动同步，默认关闭）"
                testId="mcb-drive-realtime-checkbox"
              />
              {realtimeEnabled ? (
                <p className="mcb-field-hint">
                  与云相册共用单账号小米推送长连接（MiPush，监听 micloud.cloud.disk.sync），自动合并 60 秒内的连续变动后再触发同步，并保留原有定时计划作为兜底。
                  {!enabled ? '当前任务处于停用状态，重新启用后才会建立监听。' : ''}
                </p>
              ) : null}
            </div>
  );
}
