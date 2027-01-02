import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import { DEFAULT_RECORDER_CATEGORIES } from './taskModalOptions';
import type { TaskModalController } from './useTaskModalController';

export function TaskModalRecorderScopeSection({ ctrl }: { ctrl: TaskModalController }) {
  const {
    accountId,
    recorderCategories,
    recorderTotalCount,
    recorderLoading,
    recorderError,
    selectedCategories,
    setSelectedCategories,
    loadRecorderSummary,
    toggleRecorderCategory,
  } = ctrl;

  return (
            <div className="mcb-album-box" data-testid="mcb-recorder-categories-box">
              <div className="mcb-field-row" style={{ justifyContent: 'space-between' }}>
                <span className="mcb-field-label">
                  选择要备份的录音分类
                  {recorderTotalCount !== null ? `（云端共 ${recorderTotalCount} 条）` : ''}
                </span>
                <div className="mcb-field-row">
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => void loadRecorderSummary(accountId, true)}
                    disabled={recorderLoading || !accountId}
                  >
                    {recorderLoading ? '刷新中…' : '刷新统计'}
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => setSelectedCategories(DEFAULT_RECORDER_CATEGORIES)}
                  >
                    全选
                  </button>
                  <button
                    type="button"
                    className="hg-btn hg-btn-sm"
                    onClick={() => setSelectedCategories([])}
                  >
                    清空
                  </button>
                </div>
              </div>
              {recorderError ? <p className="mcb-field-error" role="alert">{recorderError}</p> : null}
              <div className="mcb-album-list">
                {recorderCategories.map((item) => (
                  <div key={item.category} className="mcb-album-item">
                    <HyperGlassCheckbox
                      checked={selectedCategories.includes(item.category)}
                      onChange={(checked) => toggleRecorderCategory(item.category, checked)}
                      label={item.label}
                      testId={`mcb-rec-cat-${item.category}`}
                    />
                    <span className="mcb-badge">{recorderLoading ? '…' : item.count}</span>
                  </div>
                ))}
              </div>
              <p className="mcb-field-hint">
                云端回收站内的录音无法直接只读下载，因此不会纳入备份；云端删除录音不会影响 NAS 已备份文件。
              </p>
            </div>
  );
}

export function TaskModalRecorderAdvancedSection({ ctrl }: { ctrl: TaskModalController }) {
  const {
    metadataSidecar,
    setMetadataSidecar,
    audioTagBackfillMp3,
    setAudioTagBackfillMp3,
  } = ctrl;

  return (
            <>
              <div className="mcb-field">
                <HyperGlassCheckbox
                  checked={metadataSidecar}
                  onChange={setMetadataSidecar}
                  label="生成无损 JSON 伴随文件（<原文件名>.json，默认关闭）"
                  testId="mcb-rec-json-checkbox"
                />
                {metadataSidecar ? (
                  <p className="mcb-field-hint">
                    在音频文件旁写入录音时间、时长、分类、联系人/号码与备注等白名单元数据，不包含任何加密字段，也不修改原始音频字节。
                  </p>
                ) : null}
              </div>

              <div className="mcb-field">
                <HyperGlassCheckbox
                  checked={audioTagBackfillMp3}
                  onChange={setAudioTagBackfillMp3}
                  label="为缺少标签的 MP3 补写 ID3v2.3 标签（默认关闭）"
                  testId="mcb-rec-id3-checkbox"
                />
                {audioTagBackfillMp3 ? (
                  <p className="hg-modal-warn-box" style={{ margin: 0 }}>
                    仅对不含 ID3v2 头部的有效 MP3 生效（自动跳过 M4A / AAC / AMR / WAV 等非 MP3 格式）。改写文件字节会导致本地 SHA-1 与云端不一致，后续去重与深度校验将使用账本记录的落盘 SHA-1（disk_sha1）。
                  </p>
                ) : null}
              </div>
            </>
  );
}
