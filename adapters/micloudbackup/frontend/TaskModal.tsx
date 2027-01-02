import { AdaptivePicker } from '../../../frontend/src/components/AdaptivePicker';
import { FolderBrowserModal } from '../../../frontend/src/components/FolderBrowserModal';
import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassModal } from '../../../frontend/src/components/HyperGlassModal';
import { HyperGlassNumberInput } from '../../../frontend/src/components/HyperGlassNumberInput';
import { ScrollableRegion } from '../../../frontend/src/components/ScrollableRegion';
import { TimePicker } from '../../../frontend/src/components/TimePicker';
import { navigateRadioCards } from '../../../frontend/src/lib/pickerState';
import { RebuildModal } from './RebuildModal';
import { formatOverlapLabelPreview } from './overlap';
import {
  DEFAULT_TASK_META,
  DIR_PRESET_OPTIONS,
  FALLBACK_RECORDER_CATEGORY_ITEMS,
  MEDIA_FILTER_OPTIONS,
  RECORDER_DIR_PRESET_OPTIONS,
  SCHEDULE_OPTIONS,
  TASK_TYPE_CARD_OPTIONS,
  expandsMediaFilter,
  type TaskModalProps,
} from './taskModalOptions';
import { TaskModalDriveAdvancedSection, TaskModalDriveScopeSection } from './TaskModalDriveSection';
import { TaskModalGalleryAdvancedSection, TaskModalGalleryScopeSection } from './TaskModalGallerySection';
import { TaskModalRecorderAdvancedSection, TaskModalRecorderScopeSection } from './TaskModalRecorderSection';
import { TaskModalStructuredAdvancedSection, TaskModalStructuredScopeSection } from './TaskModalStructuredSection';
import { taskTypeLabel } from './types';
import { useTaskModalController } from './useTaskModalController';

export type { TaskModalProps };

export function TaskModal(props: TaskModalProps) {
  const { isOpen, onSwitchToEditTask, onClose, onSaved, onRebuildSubmitted } = props;
  const ctrl = useTaskModalController(props);
  const {
    fieldId, saveErrorId, conflictErrorId,
    taskType, name, setName, accountId, setAccountId, targetDir, setTargetDir,
    setSelectedAlbums, setSelectedShared, setSelectedDriveFolderIds,
    setRecorderCategories, setRecorderTotalCount, setRecorderError,
    setDriveFolders, setDriveRootFileCount, setDriveFoldersError,
    setNoteSummary, setNoteSummaryError, clearSaveError,
    dirPreset, setDirPreset, mediaFilter, setMediaFilter,
    schedule, setSchedule, dailyTime, setDailyTime,
    speedLimitKBps, setSpeedLimitKBps, enabled, setEnabled,
    setIncludePrivate, setPrivateConfirmed, setIncludePrivateNotes, setPrivateNotesConfirmed,
    privateConfirmOpen, setPrivateConfirmOpen, privateParentPath, setPrivateParentPath,
    browseTarget, setBrowseTarget, browseDirs, browseLoading, browseError,
    saving, rebuildDraft, setRebuildDraft, error, errorSeq, errorDirTarget,
    formStackRef, saveErrorBox, saveHadFocus, nameTouchedRef, dirTouchedRef, privateParentTouchedRef,
    editingHasLiveAccount, handleBrowseDir, handleCreateSubfolder,
    isRecorder, isDrive, isNote, isContact, isSms, isCalllog, isStructured,
    anyPrivateEnabled, effectivePrivatePreview, handleTaskTypeChange,
    diffDestOverlaps, blockingDirectoryConflicts, warningDirectoryConflicts,
    fieldErrors, mainErrorProps, numberFieldDescriptions, clearFieldSaveError,
    canOfferRebuild, handleSave, accountOptions, defaultDataRoot, editingTask,
  } = ctrl;

  return (
    <>
      <HyperGlassModal
        isOpen={isOpen}
        modalId="mcb-task-modal"
        size="wide"
        coveredByNestedModal={Boolean(browseTarget || privateConfirmOpen || rebuildDraft)}
        title={
          editingTask
            ? `编辑${taskTypeLabel(taskType)}任务：${editingTask.name}`
            : `新建${taskTypeLabel(taskType)}备份任务`
        }
        subtitle="新建或更改目标目录时须为空目录或尚未创建的目录，且不可与其他任务重叠；保存配置不会自动创建或删除文件。"
        onClose={onClose}
        dialogTestId="mcb-task-dialog"
        footer={
          <div className="mcb-modal-footer-stack">
            {error ? (
              <div
                key={errorSeq}
                ref={saveErrorBox}
                tabIndex={-1}
                id={saveErrorId}
                role="alert"
                className="hg-modal-danger-box mcb-footer-alert is-attention-highlight"
                data-testid="mcb-task-save-error"
              >
                <ScrollableRegion as="p" label="错误详情" className="mcb-footer-alert-text">
                  {error}
                </ScrollableRegion>
                {errorDirTarget ? (
                  <div className="mcb-field-row">
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      onClick={() => setBrowseTarget(errorDirTarget)}
                      data-testid="mcb-task-error-browse-btn"
                    >
                      {errorDirTarget === 'private' ? '重新选择私密父目录' : '重新选择目录'}
                    </button>
                    {canOfferRebuild && (
                      <button type="button" className="hg-btn hg-btn-sm" disabled={saving || blockingDirectoryConflicts.length > 0}
                        onClick={() => void handleSave(true)} id="mcb-task-rebuild-btn" data-testid="mcb-task-rebuild-btn">
                        核对现有文件并重建
                      </button>
                    )}
                  </div>
                ) : null}
              </div>
            ) : null}
            <div className="mcb-modal-footer-actions">
              <button type="button" className="hg-btn" onClick={onClose} disabled={saving}>
                取消
              </button>
              <button
                type="button"
                className="hg-btn hg-btn-primary"
                onClick={event => {
                  saveHadFocus.current = event.currentTarget.matches(':focus');
                  void handleSave();
                }}
                disabled={saving}
                data-testid="mcb-task-save-btn"
              >
                {saving ? '保存中…' : '保存任务'}
              </button>
            </div>
          </div>
        }
      >
        <div ref={formStackRef} className="mcb-form-stack">

          {editingTask ? (
            <div className="mcb-field-row">
              <span className="mcb-field-label">任务类型：</span>
              <span
                className={`mcb-badge ${
                  isRecorder
                    ? 'mcb-badge-recorder'
                    : isDrive
                      ? 'mcb-badge-drive'
                      : isNote
                        ? 'mcb-badge-note'
                        : isContact
                          ? 'mcb-badge-contact'
                          : isSms
                            ? 'mcb-badge-sms'
                            : isCalllog
                              ? 'mcb-badge-calllog'
                              : 'mcb-badge-primary'
                }`}
              >
                {taskTypeLabel(taskType)}
              </span>
              <span className="mcb-field-hint">编辑已有任务时不支持切换类型。</span>
            </div>
          ) : (
            <div className="mcb-field" data-testid="mcb-task-type-selector">
              <span className="mcb-field-label">备份数据类型</span>
              <div className="mcb-type-cards" role="radiogroup" aria-label="选择备份数据类型" onKeyDown={navigateRadioCards}>
                {TASK_TYPE_CARD_OPTIONS.map((opt) => {
                  const active = taskType === opt.id;
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      role="radio"
                      aria-checked={active}
                      tabIndex={active ? 0 : -1}
                      className={`mcb-type-card${active ? ' is-active' : ''}`}
                      onClick={() => handleTaskTypeChange(opt.id)}
                      data-testid={`mcb-task-type-${opt.id}`}
                    >
                      <span className="mcb-type-card-title">{opt.label}</span>
                      <span className="mcb-type-card-desc">{opt.desc}</span>
                    </button>
                  );
                })}
              </div>
            </div>
          )}

          <div className="mcb-field-row">
            <label className="mcb-field mcb-grow">
              <span className="mcb-field-label">任务名称</span>
              <input
                type="text"
                className="hg-input"
                value={name}
                {...fieldErrors('name')}
                onChange={(e) => {
                  clearFieldSaveError('name');
                  nameTouchedRef.current = true;
                  setName(e.target.value);
                }}
                placeholder={DEFAULT_TASK_META[taskType].placeholder}
                data-testid="mcb-task-name-input"
              />
            </label>
            <div className="mcb-field mcb-grow">
              <label className="mcb-field-label" htmlFor={fieldId('account')}>所属小米账号</label>
              <AdaptivePicker
                id={fieldId('account')}
                {...fieldErrors('account')}
                sheetTitle="选择小米账号"
                variant="wheel"
                options={accountOptions}
                value={accountId}
                onChange={(next) => {
                  clearFieldSaveError('account');
                  setAccountId(next);
                  setSelectedAlbums([]);
                  setSelectedShared([]);
                  setRecorderCategories(FALLBACK_RECORDER_CATEGORY_ITEMS);
                  setRecorderTotalCount(null);
                  setRecorderError('');
                  setDriveFolders([]);
                  setDriveRootFileCount(null);
                  setSelectedDriveFolderIds([]);
                  setDriveFoldersError('');
                  setNoteSummary(null);
                  setNoteSummaryError('');
                }}
                disabled={editingHasLiveAccount}
              />
              {editingTask && !editingHasLiveAccount ? (
                <span className="mcb-field-hint">
                  {isRecorder
                    ? '原所属小米账号已移除，请重新选择账号后保存。'
                    : isDrive
                      ? '原所属小米账号已移除，请重新选择账号并确认范围后保存。'
                      : isStructured
                        ? '原所属小米账号已移除，请重新选择账号后保存。'
                        : '原所属小米账号已移除，请重新选择账号并确认相册后保存。'}
                </span>
              ) : null}
            </div>
          </div>

          <div className="mcb-field">
            <label className="mcb-field-label" htmlFor={fieldId('target-dir')}>NAS 备份目标目录</label>
            <div className="mcb-field-row">
              <input
                type="text"
                className="hg-input mcb-grow"
                id={fieldId('target-dir')}
                {...mainErrorProps}
                value={targetDir}
                onChange={(e) => {
                  const nextVal = e.target.value;
                  dirTouchedRef.current = true;
                  clearSaveError();
                  setTargetDir(nextVal);
                  if (!privateParentTouchedRef.current) {
                    setPrivateParentPath(nextVal);
                  }
                }}
                placeholder={`${defaultDataRoot}/${DEFAULT_TASK_META[taskType].dirName}`}
                data-testid="mcb-task-dir-input"
              />
              <button
                type="button"
                className="hg-btn"
                id="mcb-browse-main"
                onClick={() => setBrowseTarget('main')}
              >
                浏览目录
              </button>
            </div>
            {blockingDirectoryConflicts.length > 0 ? (
              <div className="hg-modal-danger-box mcb-form-stack" role="alert" data-testid="mcb-task-dir-conflict-block">
                <p id={conflictErrorId} style={{ margin: 0 }}>
                  <strong>禁止保存（目录冲突）：</strong>
                  {blockingDirectoryConflicts.map((c) => `「${c.task.name}」（${c.detail}）`).join('；')}
                  。所有备份任务均须使用互不嵌套的独立目录；若只是想在同一目录下追加相册或调整同步范围，请直接编辑原任务，若需不同策略请另选空目录（不会自动移动或删除历史文件）。
                </p>
                {!editingTask &&
                blockingDirectoryConflicts.length === 1 &&
                onSwitchToEditTask &&
                blockingDirectoryConflicts[0].task.accountId === accountId &&
                (blockingDirectoryConflicts[0].task.taskType || 'gallery') === taskType ? (
                  <div>
                    <button
                      type="button"
                      className="hg-btn hg-btn-sm"
                      onClick={() => onSwitchToEditTask(blockingDirectoryConflicts[0].task)}
                      data-testid="mcb-switch-to-edit-overlap"
                    >
                      改为编辑原任务「{blockingDirectoryConflicts[0].task.name}」
                    </button>
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>


          {isRecorder ? (
            <TaskModalRecorderScopeSection ctrl={ctrl} />
          ) : isDrive ? (
            <TaskModalDriveScopeSection ctrl={ctrl} />
          ) : isStructured ? (
            <TaskModalStructuredScopeSection ctrl={ctrl} />
          ) : (
            <TaskModalGalleryScopeSection ctrl={ctrl} />
          )}

          {warningDirectoryConflicts.length > 0 ? (
            <div className="hg-modal-warn-box mcb-form-stack" role="status" data-testid="mcb-task-dir-conflict-warn">
              <p style={{ margin: 0 }}>
                <strong>检测到目录路径冲突：</strong>
                {warningDirectoryConflicts.map((c) => `「${c.task.name}」（${c.detail}）`).join('；')}
                。为避免不同任务或私密目录互相干扰，建议为各任务指定互不嵌套的独立目录。
              </p>
            </div>
          ) : null}

          {blockingDirectoryConflicts.length === 0 && diffDestOverlaps.length > 0 ? (
            <div className="hg-modal-warn-box mcb-form-stack" role="status" data-testid="mcb-task-overlap-warn">
              {diffDestOverlaps.length > 0 ? (
                <p style={{ margin: 0 }}>
                  <strong>
                    {isRecorder
                      ? '检测到重叠分类（落盘路径不同）：'
                      : isDrive
                        ? '检测到重叠云盘范围（落盘路径不同）：'
                        : isStructured
                          ? '检测到重叠任务（落盘路径不同）：'
                          : '检测到重叠相册（落盘路径不同）：'}
                  </strong>
                  {diffDestOverlaps
                    .map(
                      (o) =>
                        `「${o.task.name}」（${formatOverlapLabelPreview(
                          o.diffDestLabels,
                          3,
                          isRecorder ? '个分类' : isDrive ? '项范围' : isStructured ? '项' : '个相册',
                        )}）`,
                    )
                    .join('；')}
                  。因目标目录{isDrive || isStructured ? '' : '或目录组织方式'}不同，重叠{isRecorder ? '分类' : isDrive ? '范围' : isStructured ? '任务' : '相册'}会在各自目录分别保存副本。
                </p>
              ) : null}
            </div>
          ) : null}

          <div className="mcb-field-row">
            {!isDrive && !isStructured ? (
              <div className="mcb-field mcb-grow">
                <label className="mcb-field-label" htmlFor={fieldId('preset')}>目录组织方式</label>
                <AdaptivePicker
                  id={fieldId('preset')}
                {...fieldErrors('preset')}
                sheetTitle="目录组织方式"
                  variant="wheel"
                  options={isRecorder ? RECORDER_DIR_PRESET_OPTIONS : DIR_PRESET_OPTIONS}
                  value={dirPreset}
                  onChange={(v) => { clearFieldSaveError('preset'); setDirPreset(v); }}
                />
              </div>
            ) : null}
            {!isRecorder && !isDrive && !isStructured ? (
              <div className="mcb-field mcb-grow">
                <label className="mcb-field-label" htmlFor={fieldId('media')}>媒体类型筛选</label>
                <AdaptivePicker
                  id={fieldId('media')}
                {...fieldErrors('media')}
                sheetTitle="媒体类型筛选"
                  variant="wheel"
                  options={MEDIA_FILTER_OPTIONS}
                  value={mediaFilter}
                  onChange={(v) => { clearFieldSaveError('media'); setMediaFilter(v); }}
                />
              </div>
            ) : null}
            <div className="mcb-field mcb-grow">
              <label className="mcb-field-label" htmlFor={fieldId('schedule')}>定时同步策略</label>
              <AdaptivePicker
                id={fieldId('schedule')}
              {...fieldErrors('schedule')}
              sheetTitle="定时同步策略"
                variant="wheel"
                options={SCHEDULE_OPTIONS}
                value={schedule}
                onChange={(v) => { clearFieldSaveError('schedule'); setSchedule(v); }}
              />
            </div>
            {schedule === 'daily' ? (
              <div className="mcb-field">
                <TimePicker
                  label="执行时间"
                  value={dailyTime}
                  onChange={setDailyTime}
                />
              </div>
            ) : null}
          </div>
          {!isRecorder && !isDrive && !isStructured && editingTask && expandsMediaFilter(editingTask.mediaFilter, mediaFilter) ? (
            <p className="hg-modal-info-box" style={{ margin: 0 }} data-testid="mcb-cursor-reset-hint">
              保存后将自动重置该任务的相册扫描游标以补拉新增媒体类型；已同步过的文件会命中本地账本零下载跳过。
            </p>
          ) : null}

          <div className="mcb-field">
            {!isContact && !isSms && !isCalllog ? (
              <label className="mcb-field-label" htmlFor={fieldId('speed')}>下载限速（0 为不限速）</label>
            ) : null}
            <div className="mcb-field-row">
              {!isContact && !isSms && !isCalllog ? (
                <HyperGlassNumberInput
                  id={fieldId('speed')}
                  {...fieldErrors('speed')}
                  aria-describedby={numberFieldDescriptions('speed')}
                  value={speedLimitKBps}
                  onChange={(v) => { clearFieldSaveError('speed'); setSpeedLimitKBps(v); }}
                  min={0}
                  max={1048576}
                  step={512}
                  unit="KB/s"
                  stepperLabel="下载限速"
                />
              ) : null}
              <HyperGlassCheckbox
                checked={enabled}
                onChange={setEnabled}
                label="启用此任务（自动触发）"
              />
            </div>
          </div>


          {isRecorder ? (
            <TaskModalRecorderAdvancedSection ctrl={ctrl} />
          ) : isStructured ? (
            <TaskModalStructuredAdvancedSection ctrl={ctrl} />
          ) : isDrive ? (
            <TaskModalDriveAdvancedSection ctrl={ctrl} />
          ) : (
            <TaskModalGalleryAdvancedSection ctrl={ctrl} />
          )}
        </div>
      </HyperGlassModal>

      <HyperGlassModal
        isOpen={privateConfirmOpen}
        nested
        modalId="mcb-private-confirm"
        title={isNote ? '确认启用私密笔记备份' : '确认启用私密相册备份'}
        onClose={() => setPrivateConfirmOpen(false)}
        footer={
          <div className="mcb-field-row">
            <button type="button" className="hg-btn" onClick={() => setPrivateConfirmOpen(false)}>
              取消
            </button>
            <button
              type="button"
              className="hg-btn hg-btn-primary"
              onClick={() => {
                if (isNote) {
                  setPrivateNotesConfirmed(true);
                  setIncludePrivateNotes(true);
                } else {
                  setPrivateConfirmed(true);
                  setIncludePrivate(true);
                }
                setPrivateConfirmOpen(false);
              }}
              data-testid="mcb-private-confirm-btn"
            >
              我已知晓，确认启用
            </button>
          </div>
        }
      >
        <p className="hg-modal-warn-box">
          {isNote
            ? '私密笔记（folderId: 2）解密后将以明文 Markdown 与 JSON 形式备份到您指定的 NAS 目录。请确认该目录访问权限符合预期；如勾选「存为隐藏目录」，仅在 SMB 等客户端默认隐藏点文件，并非加密存储。'
            : '私密相册中的媒体文件解密后将以明文形式备份到您指定的 NAS 目录。请确认该目录访问权限符合您的预期；如勾选「存为隐藏目录」，仅在 SMB 等客户端默认隐藏点文件，并非加密存储。'}
        </p>
      </HyperGlassModal>

      {isOpen && rebuildDraft && (
        <RebuildModal draft={rebuildDraft} privateDir={anyPrivateEnabled ? effectivePrivatePreview : undefined}
          accountLabel={accountOptions.find(option => option.value === rebuildDraft.accountId)?.label || '所选小米账号'}
          onClose={() => setRebuildDraft(null)}
          onSubmitted={(created) => {
            setRebuildDraft(null);
            if (onRebuildSubmitted) onRebuildSubmitted(created);
            else if (created) onSaved(false);
            else onClose();
          }}
        />
      )}

      {browseTarget ? (
        <FolderBrowserModal
          modalId="mcb-folder-browser"
          title={browseTarget === 'main' ? '选择备份目标目录' : isNote ? '选择私密笔记父目录' : '选择私密相册父目录'}
          storageLabel="机主数据池"
          directories={browseDirs}
          initialPath={browseTarget === 'main' ? targetDir || defaultDataRoot : privateParentPath || targetDir || defaultDataRoot}
          rootPath={defaultDataRoot}
          triggerElementId={browseTarget === 'main' ? 'mcb-browse-main' : 'mcb-browse-private'}
          loadingDirectories={browseLoading}
          loadError={browseError}
          onBrowseDirectory={handleBrowseDir}
          onCreateSubfolder={handleCreateSubfolder}
          onCancel={() => setBrowseTarget(null)}
          onConfirm={(selected) => {
            clearSaveError();
            if (browseTarget === 'main') {
              dirTouchedRef.current = true;
              setTargetDir(selected);
              if (!privateParentTouchedRef.current) {
                setPrivateParentPath(selected);
              }
            } else {
              privateParentTouchedRef.current = true;
              setPrivateParentPath(selected);
            }
            setBrowseTarget(null);
          }}
        />
      ) : null}
    </>
  );
}
