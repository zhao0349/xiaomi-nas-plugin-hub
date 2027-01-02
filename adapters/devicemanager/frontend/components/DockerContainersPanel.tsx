import React from 'react';
import { HyperGlassIcon } from '../../../../frontend/src/components/HyperGlassIcon';
import type { DetailsSnapshotPayload } from '../runtime/types';
import type { DockerContainerViewModel } from '../state/hardwareModels';

export interface DockerContainersPanelProps {
  details: DetailsSnapshotPayload | null;
  containerModels: DockerContainerViewModel[];
  dockerHeaderLabel: string;
}

export const DockerContainersPanel: React.FC<DockerContainersPanelProps> = ({
  details,
  containerModels,
  dockerHeaderLabel,
}) => (
  <section className="hg-dm-panel" aria-label="Docker 容器状态与资源占用">
    <div className="hg-dm-panel-head">
      <div className="hg-dm-panel-title-wrap">
        <span className="hg-dm-section-icon" aria-hidden="true">
          <HyperGlassIcon name="plugin-container" size={18} />
        </span>
        <div>
          <h2 className="hg-dm-panel-title">Docker 容器状态与资源占用</h2>
        </div>
      </div>
      <span id="dockerMeta" className="hg-dm-cache-tag tabular-nums">
        {dockerHeaderLabel}
      </span>
    </div>

    <div id="dockerSummary" className="hg-dm-docker-summary tabular-nums">
      {details?.docker?.available === false ? (
        <span>
          Docker 状态不可用：{details.docker.error || '守护进程未运行或无访问权限'}
        </span>
      ) : (
        <>
          <span>引擎版本：{details?.docker?.version || 'Docker Engine'}</span>
          <span>·</span>
          <span>总计 {details?.docker?.counts?.total ?? containerModels.length} 个容器</span>
          <span>·</span>
          <span className="hg-tone-ok">
            运行中 {details?.docker?.counts?.running ?? 0}
          </span>
          <span>·</span>
          <span>已停止 {details?.docker?.counts?.exited ?? 0}</span>
        </>
      )}
    </div>

    <div id="dockerList" className="hg-dm-docker-list">
      {containerModels.length === 0 ? (
        <div className="hg-dm-empty-box">
          {details === null || details.docker === undefined
            ? '正在读取 Docker 容器状态…'
            : details.docker.available === false
              ? '当前未读取到容器列表'
              : '当前没有创建的 Docker 容器'}
        </div>
      ) : (
        containerModels.map((cnt) => (
          <article
            key={cnt.id}
            className={`hg-dm-docker-row${cnt.isProtectedSystem ? ' is-system' : ''}`}
          >
            <div className="hg-dm-docker-main">
              <div className="hg-dm-docker-title-row">
                <strong className="hg-dm-docker-name">{cnt.name}</strong>
                <span className={`hg-dm-status-pill hg-pill-${cnt.stateTone}`}>
                  {cnt.stateLabel}
                </span>
                {cnt.systemBadgeLabel && (
                  <span className="hg-dm-status-pill hg-pill-system">
                    <HyperGlassIcon name="shield-check" size={13} />
                    <span>{cnt.systemBadgeLabel}</span>
                  </span>
                )}
              </div>
              <div className="hg-dm-docker-meta tabular-nums">
                <span>镜像：{cnt.image}</span>
                <span>·</span>
                <span>状态：{cnt.statusText}</span>
                {cnt.portsText && cnt.portsText !== '无端口映射' && (
                  <>
                    <span>·</span>
                    <span>端口：{cnt.portsText}</span>
                  </>
                )}
              </div>
            </div>

            {cnt.statsSummary ? (
              <div className="hg-dm-docker-stats tabular-nums">
                <div className="hg-dm-docker-stat-cell">
                  <span>CPU</span>
                  <strong>{cnt.statsSummary.cpu}</strong>
                </div>
                <div className="hg-dm-docker-stat-cell">
                  <span>内存</span>
                  <strong>{cnt.statsSummary.memory}</strong>
                </div>
                <div className="hg-dm-docker-stat-cell">
                  <span>I/O 流量</span>
                  <strong>{cnt.statsSummary.io}</strong>
                </div>
                <div className="hg-dm-docker-stat-cell">
                  <span>PIDs</span>
                  <strong>{cnt.statsSummary.pids}</strong>
                </div>
              </div>
            ) : (
              <div className="hg-dm-docker-stopped-note">
                容器未运行 · 不采集实时 CPU/内存开销
              </div>
            )}
          </article>
        ))
      )}
    </div>
  </section>
);
