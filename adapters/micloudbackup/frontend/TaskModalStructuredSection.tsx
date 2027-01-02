import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { HyperGlassNumberInput } from '../../../frontend/src/components/HyperGlassNumberInput';
import { taskTypeLabel } from './types';
import type { TaskModalController } from './useTaskModalController';

export function TaskModalStructuredScopeSection({ ctrl }: { ctrl: TaskModalController }) {
  const {
    fieldId,
    privateErrorId,
    accountId,
    isNote,
    isContact,
    isSms,
    noteSummary,
    noteSummaryLoading,
    noteSummaryError,
    loadNoteSummary,
    includeTodo,
    setIncludeTodo,
    noteArchiveHistory,
    setNoteArchiveHistory,
    includePrivateNotes,
    setIncludePrivateNotes,
    privateNotesConfirmed,
    setPrivateNotesConfirmed,
    setPrivateConfirmOpen,
    privateParentPath,
    setPrivateParentPath,
    privateFolderName,
    setPrivateFolderName,
    privateHideDot,
    setPrivateHideDot,
    privateParentTouchedRef,
    privateFolderTouchedRef,
    privateParentErrorProps,
    privateFolderErrorProps,
    privateFolderValidationError,
    effectivePrivatePreview,
    setBrowseTarget,
    clearSaveError,
    clearFieldSaveError,
    contactSnapshotRetention,
    setContactSnapshotRetention,
    fieldErrors,
    numberFieldDescriptions,
    smsIncludeLocked,
    setSmsIncludeLocked,
    smsExportMarkdown,
    setSmsExportMarkdown,
    smsExportCsv,
    setSmsExportCsv,
    smsLookupContacts,
    setSmsLookupContacts,
    calllogExportCsv,
    setCalllogExportCsv,
    calllogLookupContacts,
    setCalllogLookupContacts,
  } = ctrl;

  if (isNote) {
    return (
            <>
              <div className="mcb-album-box" data-testid="mcb-note-summary-box">
                <div className="mcb-field-row" style={{ justifyContent: 'space-between' }}>
                  <span className="mcb-field-label">
                    云笔记与待办归档
                    {noteSummary
                      ? `（普通 ${noteSummary.noteCount} 条 · 私密 ${noteSummary.privateNoteCount} 条 · 待办 ${noteSummary.todoCount} 条）`
                      : ''}
                  </span>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => void loadNoteSummary(accountId, true)}
                    disabled={noteSummaryLoading || !accountId}
                  >
                    {noteSummaryLoading ? '刷新中…' : '刷新统计'}
                  </button>
                </div>
                {noteSummaryError ? <p className="mcb-field-error" role="alert">{noteSummaryError}</p> : null}
                <p className="mcb-field-hint">
                  按云端文件夹输出可读 Markdown、原始附件（attachments/）与去密后的无损 JSON（完整保留思维导图结构与元数据）。
                </p>
                <div className="mcb-form-stack" style={{ gap: 8 }}>
                  <HyperGlassCheckbox
                    checked={includeTodo}
                    onChange={setIncludeTodo}
                    label="同时备份待办清单（Todo，输出 todos/todos.md 与 todos.json）"
                    testId="mcb-note-todo-checkbox"
                  />
                  <HyperGlassCheckbox
                    checked={noteArchiveHistory}
                    onChange={setNoteArchiveHistory}
                    label="笔记修改时将旧版本归档至 _history/（默认开启）"
                    testId="mcb-note-history-checkbox"
                  />
                </div>
              </div>

              <div className="mcb-private-card">
                <HyperGlassCheckbox
                  checked={includePrivateNotes}
                  onChange={(checked) => {
                    if (checked && !privateNotesConfirmed) {
                      setPrivateConfirmOpen(true);
                    } else if (!checked) {
                      clearSaveError();
                      setIncludePrivateNotes(false);
                      setPrivateNotesConfirmed(false);
                    } else {
                      setIncludePrivateNotes(true);
                    }
                  }}
                  label={
                    <span>
                      包含私密笔记（folderId: 2
                      {noteSummary ? `，约 ${noteSummary.privateNoteCount} 条` : ''}）
                    </span>
                  }
                  testId="mcb-private-note-checkbox"
                />
                {includePrivateNotes ? (
                  <div className="mcb-form-stack">
                    <div className="mcb-field">
                      <label className="mcb-field-label" htmlFor={fieldId('private-parent')}>私密笔记父目录</label>
                      <div className="mcb-field-row">
                        <input
                          type="text"
                          className="hg-input mcb-grow"
                          id={fieldId('private-parent')}
                          {...privateParentErrorProps}
                          value={privateParentPath}
                          onChange={(e) => {
                            privateParentTouchedRef.current = true;
                            clearSaveError();
                            setPrivateParentPath(e.target.value);
                          }}
                          data-testid="mcb-private-parent-input"
                        />
                        <button
                          type="button"
                          className="hg-btn"
                          id="mcb-browse-private"
                          onClick={() => setBrowseTarget('private')}
                        >
                          选择父目录
                        </button>
                      </div>
                    </div>
                    <div className="mcb-field">
                      <label className="mcb-field-label" htmlFor={fieldId('private-folder')}>
                        子文件夹名称（禁止输入点号 `.`）
                      </label>
                      <div className="mcb-field-row">
                        <input
                          id={fieldId('private-folder')}
                          {...privateFolderErrorProps}
                          type="text"
                          className="hg-input mcb-grow"
                          value={privateFolderName}
                          onChange={(e) => {
                            privateFolderTouchedRef.current = true;
                            clearSaveError();
                            setPrivateFolderName(e.target.value);
                          }}
                          placeholder="例如：私密笔记"
                          data-testid="mcb-private-folder-input"
                        />
                        <HyperGlassCheckbox
                          checked={privateHideDot}
                          onChange={(v) => {
                            clearSaveError();
                            setPrivateHideDot(v);
                          }}
                          label="存为隐藏目录（自动加 . 前缀）"
                          testId="mcb-private-hidedot-checkbox"
                        />
                      </div>
                    </div>
                    {privateFolderValidationError ? (
                      <p className="mcb-field-error" id={privateErrorId} role="alert" data-testid="mcb-private-folder-error">
                        {privateFolderValidationError}
                      </p>
                    ) : effectivePrivatePreview ? (
                      <div className="mcb-preview-path">生效路径预览：{effectivePrivatePreview}</div>
                    ) : null}
                  </div>
                ) : (
                  <p className="mcb-field-hint">
                    私密笔记默认不勾选；启用后须单独指定父目录与隐藏文件夹名，与普通笔记完全隔离。
                  </p>
                )}
              </div>
            </>
    );
  }
  if (isContact) {
    return (
            <div className="mcb-album-box" data-testid="mcb-contact-box">
              <span className="mcb-field-label">通讯录双轨备份与历史快照</span>
              <p className="mcb-field-hint">
                每次同步输出可直接恢复至小米云/手机/Outlook 的标准 vCard 3.0（contacts_latest.vcf）、完整结构化 JSON（contacts_latest.json）与联系人头像（avatars/）；仅在内容变更时于 snapshots/ 保存时间戳快照。
              </p>
              <div className="mcb-field">
                <label className="mcb-field-label" htmlFor={fieldId('retention')}>历史快照保留上限（0 为无限保留）</label>
                <HyperGlassNumberInput
                  id={fieldId('retention')}
                  {...fieldErrors('retention')}
                  aria-describedby={numberFieldDescriptions('retention')}
                  value={contactSnapshotRetention}
                  onChange={(v) => { clearFieldSaveError('retention'); setContactSnapshotRetention(v); }}
                  min={0}
                  max={365}
                  step={1}
                  unit="份"
                  stepperLabel="历史快照保留数量"
                />
              </div>
            </div>
    );
  }
  if (isSms) {
    return (
            <div className="mcb-album-box" data-testid="mcb-sms-box">
              <span className="mcb-field-label">短信归档选项（只增不减合并，绝不删除历史短信）</span>
              <div className="mcb-form-stack" style={{ gap: 8 }}>
                <HyperGlassCheckbox
                  checked={smsIncludeLocked}
                  onChange={setSmsIncludeLocked}
                  label="包含收藏/锁定短信（/sms/locked）"
                  testId="mcb-sms-locked-checkbox"
                />
                <HyperGlassCheckbox
                  checked={smsExportMarkdown}
                  onChange={setSmsExportMarkdown}
                  label="导出按联系人归档的可读 Markdown 对话（conversations/*.md）"
                  testId="mcb-sms-md-checkbox"
                />
                <HyperGlassCheckbox
                  checked={smsExportCsv}
                  onChange={setSmsExportCsv}
                  label="导出 Excel 可直接打开的 UTF-8 CSV 表格（sms_archive.csv）"
                  testId="mcb-sms-csv-checkbox"
                />
                <HyperGlassCheckbox
                  checked={smsLookupContacts}
                  onChange={setSmsLookupContacts}
                  label="自动关联云端通讯录，在可读导出中显示「姓名 (号码)」"
                  testId="mcb-sms-contacts-checkbox"
                />
              </div>
            </div>
    );
  }
  return (
            <div className="mcb-album-box" data-testid="mcb-calllog-box">
              <span className="mcb-field-label">通话记录归档选项（与短信接口完全独立，只增不减合并）</span>
              <div className="mcb-form-stack" style={{ gap: 8 }}>
                <HyperGlassCheckbox
                  checked={calllogExportCsv}
                  onChange={setCalllogExportCsv}
                  label="导出 Excel 可直接打开的 UTF-8 CSV 表格（calllog_archive.csv）"
                  testId="mcb-calllog-csv-checkbox"
                />
                <HyperGlassCheckbox
                  checked={calllogLookupContacts}
                  onChange={setCalllogLookupContacts}
                  label="自动关联云端通讯录，在 CSV 与 JSON 中附加联系人姓名"
                  testId="mcb-calllog-contacts-checkbox"
                />
              </div>
              <p className="mcb-field-hint">
                实测小米推送通道不含独立的通话记录水位，因此本模块使用手动触发与定时计划同步。
              </p>
            </div>
  );
}

export function TaskModalStructuredAdvancedSection({ ctrl }: { ctrl: TaskModalController }) {
  const { taskType, isCalllog, realtimeEnabled, setRealtimeEnabled, enabled } = ctrl;
  if (isCalllog) return null;

  return (
            <div className="mcb-field">
              <HyperGlassCheckbox
                checked={realtimeEnabled}
                onChange={setRealtimeEnabled}
                label={`开启实时事件触发（云端${taskTypeLabel(taskType)}变化后约 60 秒自动同步，默认关闭）`}
                testId={`mcb-${taskType}-realtime-checkbox`}
              />
              {realtimeEnabled ? (
                <p className="mcb-field-hint">
                  与云相册/云盘共用单账号小米推送长连接（MiPush），自动合并 60 秒内的连续变动后再触发同步，并保留原有定时计划作为兜底。
                  {!enabled ? '当前任务处于停用状态，重新启用后才会建立监听。' : ''}
                </p>
              ) : null}
            </div>
  );
}
