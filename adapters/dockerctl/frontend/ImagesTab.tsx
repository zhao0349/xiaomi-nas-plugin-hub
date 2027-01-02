import React, { useState } from 'react';
import { HyperGlassIcon } from '../../../frontend/src/components/HyperGlassIcon';
import { validateDockerImageRef } from '../../../frontend/src/utils/formValidators';
import type { DockerImageItem } from './model';

export interface ImagesTabProps {
  sortedImages: DockerImageItem[];
  liveSnapshotLoaded: boolean;
  mutationBusy: boolean;
  activePullOrComposeKind: string | null;
  onPullImage: (imageRef: string) => Promise<boolean>;
  onRequestRemoveImage: (img: DockerImageItem, imageRowKey: string) => void;
}

export const ImagesTab: React.FC<ImagesTabProps> = ({
  sortedImages,
  liveSnapshotLoaded,
  mutationBusy,
  activePullOrComposeKind,
  onPullImage,
  onRequestRemoveImage,
}) => {
  const [pullInput, setPullInput] = useState('');
  const [pullImageError, setPullImageError] = useState<string | null>(null);
  const hasActiveOp = Boolean(activePullOrComposeKind);

  const handlePull = async () => {
    const trimmed = pullInput.trim();
    const imageCheck = validateDockerImageRef(trimmed);
    if (!imageCheck.valid) {
      setPullImageError(imageCheck.message);
      return;
    }
    setPullImageError(null);
    const ok = await onPullImage(trimmed);
    if (ok) {
      setPullInput('');
    }
  };

  return (
    <>
      <div className="hg-folder-new-row">
        <input
          type="text"
          className="hg-input"
          aria-label="镜像名称与标签"
          aria-invalid={pullImageError ? true : undefined}
          aria-describedby={pullImageError ? 'docker-pull-image-error' : undefined}
          placeholder="输入镜像名称与标签（如 lscr.io/linuxserver/transmission:latest）"
          value={pullInput}
          disabled={hasActiveOp || mutationBusy}
          onChange={(e) => {
            setPullInput(e.target.value);
            if (pullImageError) {
              setPullImageError(null);
            }
          }}
        />
        <button
          type="button"
          className="hg-btn hg-btn-primary"
          disabled={!pullInput.trim() || hasActiveOp || mutationBusy}
          onClick={() => void handlePull()}
          data-testid="docker-pull-image-btn"
        >
          <HyperGlassIcon name="download-install" size={15} />
          <span>{activePullOrComposeKind === 'pull_image' ? '正在拉取镜像…' : '拉取镜像'}</span>
        </button>
      </div>
      {pullImageError ? (
        <div
          id="docker-pull-image-error"
          role="alert"
          className="hg-modal-danger-box"
          data-testid="docker-pull-image-error"
        >
          {pullImageError}
        </div>
      ) : null}

      <div className="hg-dm-docker-list">
        {sortedImages.length === 0 ? (
          <div className="hg-modal-info-box" data-testid="docker-images-live-empty-state">
            {!liveSnapshotLoaded
              ? '尚未获取到 Docker 本地镜像列表，请刷新重试。'
              : '当前暂无本地 Docker 镜像。'}
          </div>
        ) : null}
        {sortedImages.map((img) => {
          const imageRowKey = `${encodeURIComponent(img.repository)}:${encodeURIComponent(img.tag)}:${encodeURIComponent(img.id)}`;
          return (
            <div
              key={imageRowKey}
              className="hg-dm-docker-row"
              data-testid={`docker-image-row-${img.repository}`}
            >
              <div className="hg-dm-docker-main">
                <div className="hg-dm-docker-title-row">
                  <span className="hg-dm-docker-name">
                    {img.repository}:{img.tag}
                  </span>
                  <span
                    className={`hg-dm-status-pill ${
                      img.inUse ? 'hg-pill-ok' : 'hg-pill-neutral'
                    }`}
                  >
                    {img.inUse ? '使用中' : '未挂载'}
                  </span>
                </div>
                <div className="hg-dm-docker-meta hg-tabular-nums">
                  <span>镜像 ID：{img.id}</span>
                  <span>·</span>
                  <span>{img.pulledAtLabel}</span>
                  <span>·</span>
                  <span>{img.createdAtLabel}</span>
                </div>
              </div>
              <div className="hg-dm-docker-stat-cell hg-tabular-nums">
                <span>体积</span>
                <strong>{img.sizeText}</strong>
              </div>
              {!img.inUse ? (
                <button
                  id={`docker-image-remove-btn-${imageRowKey}`}
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-danger-subtle"
                  disabled={mutationBusy}
                  onClick={() => onRequestRemoveImage(img, imageRowKey)}
                  data-testid={`docker-image-remove-${img.repository}`}
                >
                  删除镜像
                </button>
              ) : null}
            </div>
          );
        })}
      </div>
    </>
  );
};
