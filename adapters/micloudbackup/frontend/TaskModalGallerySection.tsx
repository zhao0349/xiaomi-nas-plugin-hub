import { HyperGlassCheckbox } from '../../../frontend/src/components/HyperGlassCheckbox';
import type { TaskModalController } from './useTaskModalController';

export function TaskModalGalleryScopeSection({ ctrl }: { ctrl: TaskModalController }) {
  const {
    fieldId,
    privateErrorId,
    accountId,
    privateAlbumInfo,
    albumsLoading,
    albumsError,
    hideEmpty,
    setHideEmpty,
    albumSearch,
    setAlbumSearch,
    visibleAlbums,
    selectedAlbums,
    setSelectedAlbums,
    selectedShared,
    setSelectedShared,
    loadAlbums,
    toggleAlbum,
    includePrivate,
    setIncludePrivate,
    privateConfirmed,
    setPrivateConfirmed,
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
  } = ctrl;

  return (
            <>
              <div className="mcb-album-box">
            <div className="mcb-field-row" style={{ justifyContent: 'space-between' }}>
              <span className="mcb-field-label">选择要备份的普通/共享相册（已排除私密相册）</span>
              <div className="mcb-field-row">
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => void loadAlbums(accountId, true)}
                  disabled={albumsLoading || !accountId}
                >
                  {albumsLoading ? '刷新中…' : '刷新相册'}
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => {
                    setSelectedAlbums(visibleAlbums.filter((a) => !a.isShared).map((a) => a.albumId));
                    setSelectedShared(visibleAlbums.filter((a) => a.isShared).map((a) => a.albumId));
                  }}
                >
                  全选可见
                </button>
                <button
                  type="button"
                  className="hg-btn hg-btn-sm"
                  onClick={() => {
                    setSelectedAlbums([]);
                    setSelectedShared([]);
                  }}
                >
                  清空
                </button>
              </div>
            </div>
            <div className="mcb-field-row">
              <input
                type="text"
                className="hg-input mcb-grow"
                value={albumSearch}
                onChange={(e) => setAlbumSearch(e.target.value)}
                aria-label="筛选相册名称"
                placeholder="筛选相册名称…"
              />
              <HyperGlassCheckbox
                checked={hideEmpty}
                onChange={setHideEmpty}
                label="隐藏空相册"
              />
            </div>
            {albumsError ? <p className="mcb-field-error" role="alert">{albumsError}</p> : null}
            <div className="mcb-album-list">
              {visibleAlbums.length === 0 ? (
                <p className="mcb-field-hint">{albumsLoading ? '正在加载云相册列表…' : '暂无匹配相册'}</p>
              ) : (
                visibleAlbums.map((alb) => {
                  const checked = alb.isShared
                    ? selectedShared.includes(alb.albumId)
                    : selectedAlbums.includes(alb.albumId);
                  return (
                    <div key={alb.albumId} className="mcb-album-item">
                      <HyperGlassCheckbox
                        checked={checked}
                        onChange={(v) => toggleAlbum(alb, v)}
                        label={
                          <span>
                            {alb.name}
                            {alb.isShared ? '（共享）' : ''}
                          </span>
                        }
                      />
                      <span className="mcb-badge">{alb.count}</span>
                    </div>
                  );
                })
              )}
            </div>
          </div>

          <div className="mcb-private-card">
            <HyperGlassCheckbox
              checked={includePrivate}
              onChange={(checked) => {
                if (checked && !privateConfirmed) {
                  setPrivateConfirmOpen(true);
                } else if (!checked) {
                  clearSaveError();
                  setIncludePrivate(false);
                  setPrivateConfirmed(false);
                } else {
                  setIncludePrivate(true);
                }
              }}
              label={
                <span>
                  包含私密相册（ID: 1000
                  {privateAlbumInfo?.present ? `，约 ${privateAlbumInfo.count} 项` : ''}）
                </span>
              }
              testId="mcb-private-checkbox"
            />
            {includePrivate ? (
              <div className="mcb-form-stack">
                <div className="mcb-field">
                  <label className="mcb-field-label" htmlFor={fieldId('private-parent')}>私密相册父目录</label>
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
                      placeholder="例如：私密相册"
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
                私密相册默认不勾选，且已从「全选普通相册」中隔离；启用后可单独指定父目录与隐藏文件夹名。
              </p>
            )}
          </div>
            </>
  );
}

export function TaskModalGalleryAdvancedSection({ ctrl }: { ctrl: TaskModalController }) {
  const {
    realtimeEnabled,
    setRealtimeEnabled,
    enabled,
    xmpSidecar,
    setXmpSidecar,
    exifBackfillJpeg,
    setExifBackfillJpeg,
  } = ctrl;

  return (
            <>
              <div className="mcb-field">
                <HyperGlassCheckbox
                  checked={realtimeEnabled}
                  onChange={setRealtimeEnabled}
                  label="开启实时事件触发（云端相册变化后约 60 秒自动同步，默认关闭）"
                  testId="mcb-realtime-checkbox"
                />
                {realtimeEnabled ? (
                  <p className="mcb-field-hint">
                    基于小米云原生推送长连接（MiPush），自动合并 60 秒内的连续变动后再触发同步，并保留原有定时计划作为兜底。
                    {!enabled ? '当前任务处于停用状态，重新启用后才会建立监听。' : ''}
                  </p>
                ) : null}
              </div>

              <div className="mcb-field">
                <HyperGlassCheckbox
                  checked={xmpSidecar}
                  onChange={setXmpSidecar}
                  label="生成无损 XMP 伴随文件（<原文件名>.xmp，默认关闭）"
                  testId="mcb-xmp-checkbox"
                />
                {xmpSidecar ? (
                  <p className="mcb-field-hint">
                    与原始媒体文件并排写入拍摄时间、相册名及可用相机/地理信息，不修改原文件字节（保持 SHA-1 不变）。对已有任务仅作用于后续新同步及校验补拉的文件。
                  </p>
                ) : null}
              </div>

              <div className="mcb-field">
                <HyperGlassCheckbox
                  checked={exifBackfillJpeg}
                  onChange={setExifBackfillJpeg}
                  label="为缺少拍摄时间的 JPEG 补写 EXIF DateTimeOriginal（默认关闭）"
                  testId="mcb-exif-checkbox"
                />
                {exifBackfillJpeg ? (
                  <p className="hg-modal-warn-box" style={{ margin: 0 }}>
                    仅对缺少 DateTimeOriginal 的 JPEG 生效（不修改视频/HEIC/RAW）。改写文件字节会导致本地文件 SHA-1 与云端不一致，后续去重将仅依赖本地同步账本。
                  </p>
                ) : null}
              </div>
            </>
  );
}
