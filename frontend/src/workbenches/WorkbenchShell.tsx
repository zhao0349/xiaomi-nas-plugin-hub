import React, { StrictMode, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { HyperGlassIcon, type HyperGlassIconName } from '../components/HyperGlassIcon';
import { ThemeProvider, ThemeSwitch } from '../components/ThemeProvider';
import {
  type ManagedM5cPluginId,
  resolveInitialWorkbenchExecutionMode,
  type WorkbenchExecutionMode,
} from '../lib/m5cWorkbenches';
import { resolveWorkbenchRuntimeContext } from '../lib/workbenchClient';

export interface StandaloneWorkbenchMeta {
  pluginId: ManagedM5cPluginId;
  label: string;
  subtitle: string;
  icon: HyperGlassIconName;
  port: number;
}

export interface WorkbenchShellProps {
  meta: StandaloneWorkbenchMeta;
  executionMode: WorkbenchExecutionMode;
  onExecutionModeChange?: (nextMode: WorkbenchExecutionMode) => void;
  children: React.ReactNode;
}

export const WorkbenchShell: React.FC<WorkbenchShellProps> = ({
  meta,
  executionMode,
  onExecutionModeChange,
  children,
}) => {
  const handleReturnToMarket = () => {
    if (typeof window !== 'undefined' && window.frameElement?.classList.contains('managed-plugin-frame')) {
      try {
        window.parent.postMessage(
          { type: 'xiaomi-nas-return-to-market', pluginId: meta.pluginId },
          window.location.origin,
        );
        return;
      } catch {
        // Cross-origin parent fallback navigates directly to market path
      }
    }
    const ctx = resolveWorkbenchRuntimeContext(meta.pluginId);
    const fallbackMarketUrl = ctx?.marketPath || '/';
    if (typeof window !== 'undefined') {
      window.location.assign(fallbackMarketUrl);
    }
  };

  return (
    <ThemeProvider>
      <div
        className="hg-app-shell"
        data-testid={`standalone-workbench-${meta.pluginId}`}
        data-execution-mode={executionMode}
      >
        <header className="hg-topbar">
          <div className="hg-topbar-inner">
            <div className="hg-brand-zone">
              <button
                type="button"
                className="hg-btn hg-btn-glass hg-btn-sm hg-btn-return"
                aria-label="返回插件市场"
                onClick={handleReturnToMarket}
                data-return-to-market="true"
                data-testid="m5c-return-market-btn"
              >
                <HyperGlassIcon name="arrow-left" size={15} />
                <span>
                  返回<span className="hg-topbar-btn-label">插件市场</span>
                </span>
              </button>
              <span className="hg-brand-logo" aria-hidden="true">
                <HyperGlassIcon name={meta.icon} size={18} />
              </span>
              <h1 className="hg-brand-title" data-testid="m5c-workbench-title">
                {meta.label}
              </h1>
            </div>

            <div className="hg-topbar-meta">
              <span>{meta.subtitle}</span>
              <span className="hg-topbar-sep" aria-hidden="true">
                ·
              </span>
              <span className="hg-tabular-nums">受管端口 {meta.port}</span>
              {executionMode === 'demo' ? (
                <>
                  <span className="hg-topbar-sep" aria-hidden="true">
                    ·
                  </span>
                  <span data-testid="m5c-topbar-mode-label">
                    交互演示沙箱（非真实设备状态）
                  </span>
                </>
              ) : null}
            </div>

            <div className="hg-topbar-actions">
              <ThemeSwitch />
            </div>
          </div>
        </header>

        <main className="hg-main">
          {executionMode === 'demo' ? (
            <div
              className="hg-modal-danger-box"
              role="region"
              aria-label="工作台演示模式说明"
              data-testid="m5c-execution-mode-banner"
              style={{
                display: 'flex',
                flexWrap: 'wrap',
                alignItems: 'center',
                justifyContent: 'space-between',
                gap: 12,
                marginBottom: 14,
              }}
            >
              <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                <strong data-testid="m5c-execution-mode-heading">
                  交互演示模式 · 非真实 NAS 设备状态
                </strong>
                <span style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>
                  当前界面处于前端状态机演示沙箱，所有操作仅在浏览器内存中模拟流转，不会实际写入 NAS 后端状态。
                </span>
              </div>
              {onExecutionModeChange ? (
                <button
                  type="button"
                  className="hg-btn hg-btn-sm hg-btn-glass"
                  onClick={() => onExecutionModeChange('live')}
                  data-testid="m5c-toggle-execution-mode-btn"
                >
                  切换至真实设备模式
                </button>
              ) : null}
            </div>
          ) : null}

          {children}
        </main>
      </div>
    </ThemeProvider>
  );
};

interface StandaloneEntryRootProps {
  meta: StandaloneWorkbenchMeta;
  renderWorkbench: (executionMode: WorkbenchExecutionMode) => React.ReactNode;
}

const StandaloneEntryRoot: React.FC<StandaloneEntryRootProps> = ({ meta, renderWorkbench }) => {
  const [executionMode, setExecutionMode] = useState<WorkbenchExecutionMode>(() =>
    resolveInitialWorkbenchExecutionMode({
      isHubPreview: false,
      search: typeof window !== 'undefined' ? window.location.search : '',
    }),
  );

  return (
    <WorkbenchShell
      meta={meta}
      executionMode={executionMode}
      onExecutionModeChange={setExecutionMode}
    >
      {renderWorkbench(executionMode)}
    </WorkbenchShell>
  );
};

export function mountStandaloneWorkbench(
  meta: StandaloneWorkbenchMeta,
  renderWorkbench: (executionMode: WorkbenchExecutionMode) => React.ReactNode,
): void {
  if (typeof document === 'undefined') {
    return;
  }
  const container = document.getElementById('root');
  if (!container) {
    return;
  }
  createRoot(container).render(
    <StrictMode>
      <StandaloneEntryRoot meta={meta} renderWorkbench={renderWorkbench} />
    </StrictMode>,
  );
}
