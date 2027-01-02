import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  formatOfficialAppStatus,
  partitionOfficialApps,
  type OfficialAppItem,
} from '../lib/pluginCardState';
import { formatOfficialAppsMonitorAnnouncement } from '../lib/liveStatusAnnouncement';
import { HyperGlassIcon } from './HyperGlassIcon';
import { LiveStatusRegion, useDebouncedStatusAnnouncement } from './LiveStatusRegion';
import { SrOnly } from './SrOnly';
import { StatusPill } from './StatusPill';

export interface OfficialAppsMonitorProps {
  apps: ReadonlyArray<OfficialAppItem>;
}

interface OfficialAppsMonitorContentProps {
  normalApps: OfficialAppItem[];
  officialNormalApps: OfficialAppItem[];
  otherNormalApps: OfficialAppItem[];
  abnormalApps: OfficialAppItem[];
}

const OfficialAppsMonitorContent: React.FC<OfficialAppsMonitorContentProps> = ({
  normalApps,
  officialNormalApps,
  otherNormalApps,
  abnormalApps,
}) => {
  const [popoverOpen, setPopoverOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  const hasAbnormal = abnormalApps.length > 0;
  const monitorStatusMessage = formatOfficialAppsMonitorAnnouncement({
    abnormalCount: abnormalApps.length,
    normalCount: normalApps.length,
  });
  const monitorAnnouncement = useDebouncedStatusAnnouncement(monitorStatusMessage, {
    delayMs: 0,
  });

  // Close popover if there are no longer any normal apps
  useEffect(() => {
    if (normalApps.length === 0 && popoverOpen) {
      setPopoverOpen(false);
    }
  }, [normalApps.length, popoverOpen]);

  // Dismiss popover on outside click (Shadow DOM composedPath-safe) or Escape
  useEffect(() => {
    if (!popoverOpen || typeof document === 'undefined') {
      return undefined;
    }

    const isInsidePopoverArea = (event: Event): boolean => {
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      if (path.length > 0) {
        return Boolean(
          (popoverRef.current && path.includes(popoverRef.current)) ||
            (triggerRef.current && path.includes(triggerRef.current)),
        );
      }
      const target = event.target as Node | null;
      return Boolean(
        target &&
          (popoverRef.current?.contains(target) || triggerRef.current?.contains(target)),
      );
    };

    const handlePointerDown = (event: PointerEvent) => {
      if (!isInsidePopoverArea(event)) {
        setPopoverOpen(false);
      }
    };

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setPopoverOpen(false);
        triggerRef.current?.focus();
      }
    };

    document.addEventListener('pointerdown', handlePointerDown);
    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('pointerdown', handlePointerDown);
      document.removeEventListener('keydown', handleKeyDown);
    };
  }, [popoverOpen]);

  const renderNormalAppItem = (app: OfficialAppItem) => (
    <li
      key={app.id}
      className="hg-official-popover-item"
      data-testid={`official-app-normal-item-${app.id}`}
    >
      <span className="hg-official-popover-name">
        <span className="hg-official-dot is-ok" aria-hidden="true" />
        <span>{app.name}</span>
        {app.version ? (
          <span className="hg-official-popover-ver hg-tabular-nums">v{app.version}</span>
        ) : null}
      </span>
      <span className="hg-official-popover-state">运行中</span>
    </li>
  );

  return (
    <section
      className={hasAbnormal ? 'hg-coexistence-bar is-alert' : 'hg-coexistence-bar'}
      aria-label="其他应用运行状态监测"
      data-testid="official-apps-monitor"
    >
      <LiveStatusRegion
        message={monitorAnnouncement}
        testId="official-apps-live-status"
      />
      <div className="hg-coexistence-left">
        <span className="hg-coexistence-title-group">
          <span
            className={`hg-coexistence-icon${hasAbnormal ? ' is-alert' : ''}`}
            aria-hidden="true"
          >
            <HyperGlassIcon name={hasAbnormal ? 'alert-triangle' : 'shield-check'} size={16} />
          </span>
          <span className="hg-coexistence-label">其他应用监测</span>
        </span>
      </div>

      <div id="officialAppList" className="hg-official-pills">
        {abnormalApps.map((app) => {
          const statusLabel = formatOfficialAppStatus(app.status);
          return (
            <StatusPill
              key={app.id}
              mode="disclosure"
              className="hg-official-abnormal-pill"
              testId={`official-app-abnormal-${app.id}`}
              popoverTestId={`official-app-abnormal-popover-${app.id}`}
              popoverLabel={`${app.name} 异常状态与排查建议`}
              popoverMinWidth={272}
              content={
                <div className="hg-official-abnormal-popover-body">
                  <div className="hg-official-abnormal-popover-head">
                    <span className="hg-official-popover-name">
                      <span className="hg-official-dot is-danger" aria-hidden="true" />
                      <span>{app.name}</span>
                      {app.version ? (
                        <span className="hg-official-popover-ver hg-tabular-nums">v{app.version}</span>
                      ) : null}
                    </span>
                    <span className="hg-official-abnormal-popover-status">{statusLabel}</span>
                  </div>
                  <p className="hg-official-abnormal-popover-recovery">
                    请在小米官方应用市场或原安装渠道排查或启动
                  </p>
                </div>
              }
            >
              <span className="hg-official-dot is-danger" aria-hidden="true" />
              <span className="hg-official-abnormal-label">异常：{app.name}</span>
            </StatusPill>
          );
        })}

        {normalApps.length > 0 ? (
          <div className="hg-official-normal-anchor" style={{ position: 'static' }}>
            <span
              className="hg-official-normal-pill"
              data-testid="official-apps-normal-pill"
            >
              <span className="hg-official-dot is-ok" aria-hidden="true" />
              <span className="hg-official-normal-label">正常运行</span>
              <button
                ref={triggerRef}
                type="button"
                className="hg-official-count-btn hg-tabular-nums"
                aria-expanded={popoverOpen}
                aria-controls="officialAppsNormalPopover"
                data-testid="official-apps-normal-trigger"
                onClick={() => setPopoverOpen((prev) => !prev)}
              >
                <span data-testid="official-apps-normal-count">+{normalApps.length}</span>
                <SrOnly>{' 个正常运行中的应用，点击查看列表'}</SrOnly>
              </button>
            </span>

            {popoverOpen ? (
              <div
                id="officialAppsNormalPopover"
                ref={popoverRef}
                className="hg-official-popover"
                style={{
                  // Use the monitor bar as the containing block inside the Xiaomi desktop window.
                  right: 0, left: 'auto', width: 320, minWidth: 0, maxWidth: '100%', boxSizing: 'border-box',
                }}
                role="region"
                aria-label="正常运行中的应用列表"
                data-testid="official-apps-normal-popover"
              >
                {officialNormalApps.length > 0 ? (
                  <>
                    <div
                      className="hg-official-popover-head"
                      data-testid="official-apps-group-official"
                    >
                      <span>正常运行中的官方应用（{officialNormalApps.length}）</span>
                    </div>
                    <ul className="hg-official-popover-list">
                      {officialNormalApps.map(renderNormalAppItem)}
                    </ul>
                  </>
                ) : null}

                {otherNormalApps.length > 0 ? (
                  <>
                    <div
                      className={
                        officialNormalApps.length > 0
                          ? 'hg-official-popover-head hg-official-popover-subhead'
                          : 'hg-official-popover-head'
                      }
                      data-testid="official-apps-group-other"
                    >
                      <span>正常运行中的其他应用（{otherNormalApps.length}）</span>
                    </div>
                    <ul className="hg-official-popover-list">
                      {otherNormalApps.map(renderNormalAppItem)}
                    </ul>
                  </>
                ) : null}

                <p className="hg-official-popover-note" data-testid="official-apps-scope-note">
                  包括官方内置的系统应用、官方应用市场安装的应用，以及其他任何不属于本项目管理、但在应用列表中注册的应用。
                </p>

                <div className="hg-official-popover-foot">
                  只读监测 · 安装、启停与更新请前往小米官方应用市场或原安装渠道
                </div>
              </div>
            ) : null}
          </div>
        ) : null}
      </div>
    </section>
  );
};

export const OfficialAppsMonitor: React.FC<OfficialAppsMonitorProps> = ({ apps }) => {
  const { normalApps, officialNormalApps, otherNormalApps, abnormalApps } = useMemo(
    () => partitionOfficialApps(apps),
    [apps],
  );

  if (normalApps.length + abnormalApps.length === 0) {
    return null;
  }

  return (
    <OfficialAppsMonitorContent
      normalApps={normalApps}
      officialNormalApps={officialNormalApps}
      otherNormalApps={otherNormalApps}
      abnormalApps={abnormalApps}
    />
  );
};
