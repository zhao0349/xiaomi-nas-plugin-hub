import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import {
  formatOfficialAppStatus,
  partitionOfficialApps,
  type OfficialAppItem,
} from '../lib/pluginCardState';
import { HyperGlassIcon } from './HyperGlassIcon';

export interface OfficialAppsMonitorProps {
  apps: ReadonlyArray<OfficialAppItem>;
}

export const OfficialAppsMonitor: React.FC<OfficialAppsMonitorProps> = ({ apps }) => {
  const { normalApps, abnormalApps } = useMemo(() => partitionOfficialApps(apps), [apps]);
  const [popoverOpen, setPopoverOpen] = useState(false);
  const [popoverOffsetPx, setPopoverOffsetPx] = useState(0);

  const anchorRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const popoverRef = useRef<HTMLDivElement | null>(null);

  const totalInstalled = normalApps.length + abnormalApps.length;
  const hasAbnormal = abnormalApps.length > 0;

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

  // Clamp popover inside viewport margins so narrow 360px screens never horizontally overflow
  useLayoutEffect(() => {
    if (!popoverOpen || typeof window === 'undefined') {
      setPopoverOffsetPx(0);
      return;
    }
    const anchorEl = anchorRef.current;
    const popEl = popoverRef.current;
    if (!anchorEl || !popEl) {
      return;
    }
    const margin = 12;
    const popRect = popEl.getBoundingClientRect();
    const anchorRect = anchorEl.getBoundingClientRect();
    const minLeft = margin;
    const maxRight = window.innerWidth - margin;
    const unshiftedLeft = anchorRect.left;
    const unshiftedRight = unshiftedLeft + popRect.width;

    let shift = 0;
    if (unshiftedRight > maxRight) {
      shift = maxRight - unshiftedRight;
    }
    if (unshiftedLeft + shift < minLeft) {
      shift = minLeft - unshiftedLeft;
    }
    setPopoverOffsetPx(Math.round(shift));
  }, [popoverOpen, normalApps.length, abnormalApps.length]);

  if (totalInstalled === 0) {
    return null;
  }

  return (
    <section
      className={hasAbnormal ? 'hg-coexistence-bar is-alert' : 'hg-coexistence-bar'}
      aria-label="官方应用运行状态监测"
      aria-live="polite"
      data-testid="official-apps-monitor"
    >
      <div className="hg-coexistence-left">
        <span
          className={`hg-coexistence-icon${hasAbnormal ? ' is-alert' : ''}`}
          aria-hidden="true"
        >
          <HyperGlassIcon name={hasAbnormal ? 'alert-triangle' : 'shield-check'} size={16} />
        </span>
        <span className="hg-coexistence-label">官方应用监测</span>
      </div>

      <div id="officialAppList" className="hg-official-pills">
        {abnormalApps.map((app) => (
          <span
            key={app.id}
            className="hg-official-abnormal-pill"
            data-testid={`official-app-abnormal-${app.id}`}
            title={`${app.name}${app.version ? ` v${app.version}` : ''} · ${formatOfficialAppStatus(app.status)}（请在小米官方应用市场排查或启动）`}
          >
            <span className="hg-official-dot is-danger" aria-hidden="true" />
            <span className="hg-official-abnormal-label">异常：{app.name}</span>
          </span>
        ))}

        {normalApps.length > 0 ? (
          <div className="hg-official-normal-anchor" ref={anchorRef}>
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
                aria-label={`查看 ${normalApps.length} 个正常运行中的官方应用`}
                data-testid="official-apps-normal-trigger"
                onClick={() => setPopoverOpen((prev) => !prev)}
              >
                +{normalApps.length}
              </button>
            </span>

            {popoverOpen ? (
              <div
                id="officialAppsNormalPopover"
                ref={popoverRef}
                className="hg-official-popover"
                style={{
                  transform: `translate3d(${popoverOffsetPx}px, 0, 0)`,
                }}
                role="region"
                aria-label="正常运行中的官方应用列表"
                data-testid="official-apps-normal-popover"
              >
                <div className="hg-official-popover-head">
                  <span>正常运行中的官方应用（{normalApps.length}）</span>
                </div>
                <ul className="hg-official-popover-list">
                  {normalApps.map((app) => (
                    <li
                      key={app.id}
                      className="hg-official-popover-item"
                      data-testid={`official-app-normal-item-${app.id}`}
                    >
                      <span className="hg-official-popover-name">
                        <span className="hg-official-dot is-ok" aria-hidden="true" />
                        <span>{app.name}</span>
                        {app.version ? (
                          <span className="hg-official-popover-ver hg-tabular-nums">
                            v{app.version}
                          </span>
                        ) : null}
                      </span>
                      <span className="hg-official-popover-state">运行中</span>
                    </li>
                  ))}
                </ul>
                <div className="hg-official-popover-foot">
                  只读监测 · 安装、启停与更新请前往小米官方应用市场
                </div>
              </div>
            ) : null}
          </div>
        ) : null}
      </div>
    </section>
  );
};
