import React, { StrictMode, useMemo, useRef, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { HyperGlassIcon, type HyperGlassIconName } from '../components/HyperGlassIcon';
import { ThemeProvider } from '../components/ThemeProvider';
import { useDesktopScrollViewport } from '../components/useDesktopScrollViewport';
import { detectFrontendHostChannel, formatHostChannelLabel } from '../lib/navigation';
import {
  type StandaloneWorkbenchPluginId,
  resolveInitialWorkbenchExecutionMode,
  type WorkbenchExecutionMode,
} from '../lib/pluginWorkbenches';
import {
  PLUGIN_SESSION_HEADER_MAP,
  buildEndpointUrl,
  resolveWorkbenchRuntimeContext,
  setInlineWorkbenchRuntimeContext,
} from '../lib/workbenchClient';

export interface StandaloneWorkbenchMeta {
  pluginId: StandaloneWorkbenchPluginId;
  label: string;
  subtitle?: string;
  icon: HyperGlassIconName;
  iconFile?: string;
  port: number;
}

export function resolveWorkbenchBrandIconUrl(
  pluginId: StandaloneWorkbenchPluginId,
  iconFile?: string,
): string {
  const file = iconFile ?? (pluginId === 'motrix' ? 'icon.png' : 'icon.svg');
  const ctx = resolveWorkbenchRuntimeContext(pluginId);
  if (ctx?.basePath) {
    return buildEndpointUrl(ctx.basePath, `/${file}`, ctx.assetBase);
  }
  return `./${file}`;
}

export interface PluginInlineMountContext {
  basePath?: string;
  marketPath?: string;
  session?: string;
  csrf?: string;
  assetBase?: string;
  shadowHost?: ShadowRoot | null;
  onReturn?: (() => void) | null;
}

export interface WorkbenchShellProps {
  meta: StandaloneWorkbenchMeta;
  executionMode: WorkbenchExecutionMode;
  onExecutionModeChange?: (nextMode: WorkbenchExecutionMode) => void;
  onReturn?: (() => void) | null;
  themeTarget?: HTMLElement | ShadowRoot | null;
  children: React.ReactNode;
}

export const WorkbenchShell: React.FC<WorkbenchShellProps> = ({
  meta,
  executionMode,
  onExecutionModeChange,
  onReturn,
  themeTarget,
  children,
}) => {
  const hostChannel = useMemo(() => detectFrontendHostChannel(), []);
  const shellRef = useRef<HTMLDivElement | null>(null);
  useDesktopScrollViewport(hostChannel, shellRef);

  const isInlineFrame =
    typeof window !== 'undefined' && Boolean(window.frameElement?.classList?.contains('managed-plugin-frame'));
  const hideStandaloneDesktopReturn =
    typeof onReturn !== 'function' &&
    !isInlineFrame &&
    hostChannel === 'desktop_micro_app';

  const brandIconUrl = resolveWorkbenchBrandIconUrl(meta.pluginId, meta.iconFile);

  const handleReturnToMarket = () => {
    if (typeof onReturn === 'function') {
      onReturn();
      return;
    }
    if (isInlineFrame) {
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
    <ThemeProvider themeTarget={themeTarget}>
      <div
        ref={shellRef}
        className="hg-app-shell"
        data-host-channel={hostChannel}
        data-hg-scroll-container={hostChannel === 'desktop_micro_app' ? 'true' : undefined}
        data-testid={`standalone-workbench-${meta.pluginId}`}
        data-execution-mode={executionMode}
      >
        <header className="hg-topbar">
          <div className="hg-topbar-inner">
            <div className="hg-brand-zone">
              {!hideStandaloneDesktopReturn ? (
                <button
                  type="button"
                  className="hg-btn hg-btn-glass hg-btn-sm hg-btn-return"
                  aria-label="返回插件市场"
                  onClick={handleReturnToMarket}
                  data-return-to-market="true"
                  data-testid="workbench-return-market-btn"
                >
                  <HyperGlassIcon name="arrow-left" size={15} />
                  <span>
                    返回<span className="hg-topbar-btn-label">插件市场</span>
                  </span>
                </button>
              ) : null}
              <img className="hg-brand-logo" src={brandIconUrl} alt="" />
              <h1 className="hg-brand-title" data-testid="workbench-title">
                {meta.label}
              </h1>
            </div>
          </div>
        </header>

        <main className="hg-main">
          <div className="hg-status-strip" role="status" data-testid="workbench-status-strip">
            <span className="hg-status-chip hg-tabular-nums">受管端口：{meta.port}</span>
            <span className="hg-status-chip">通道：{formatHostChannelLabel(hostChannel)}</span>
            {executionMode === 'demo' ? (
              <span className="hg-status-chip" data-testid="workbench-topbar-mode-label">
                交互演示沙箱
              </span>
            ) : null}
          </div>
          {executionMode === 'demo' ? (
            <div
              className="hg-modal-danger-box"
              role="region"
              aria-label="工作台演示模式说明"
              data-testid="workbench-execution-mode-banner"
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
                <strong data-testid="workbench-execution-mode-heading">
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
                  data-testid="workbench-toggle-execution-mode-btn"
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
  onReturn?: (() => void) | null;
  themeTarget?: HTMLElement | ShadowRoot | null;
}

const StandaloneEntryRoot: React.FC<StandaloneEntryRootProps> = ({
  meta,
  renderWorkbench,
  onReturn,
  themeTarget,
}) => {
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
      onReturn={onReturn}
      themeTarget={themeTarget}
    >
      {renderWorkbench(executionMode)}
    </WorkbenchShell>
  );
};

type PluginUiMountFn = (
  root: Document | ShadowRoot | HTMLElement,
  context?: PluginInlineMountContext,
) => () => void;

type GlobalWithRegistry = {
  XiaomiNasPluginUI?: Record<string, { mount: PluginUiMountFn }>;
  rawWindow?: GlobalWithRegistry;
  proxyWindow?: GlobalWithRegistry;
};

export function registerGlobalWorkbenchMount(
  pluginId: StandaloneWorkbenchPluginId,
  mountFn: PluginUiMountFn,
): void {
  const targets: Array<GlobalWithRegistry | undefined> = [];
  if (typeof globalThis !== 'undefined') {
    targets.push(globalThis as unknown as GlobalWithRegistry);
  }
  if (typeof window !== 'undefined') {
    const winObj = window as unknown as GlobalWithRegistry;
    targets.push(winObj);
    try {
      if (winObj.rawWindow) {
        targets.push(winObj.rawWindow);
      }
      if (winObj.proxyWindow) {
        targets.push(winObj.proxyWindow);
      }
    } catch {
      // Ignore sandbox getter errors when probing micro-app window bridges
    }
  }
  const seen = new Set<GlobalWithRegistry>();
  for (const target of targets) {
    if (!target || seen.has(target)) {
      continue;
    }
    seen.add(target);
    try {
      target.XiaomiNasPluginUI = target.XiaomiNasPluginUI ?? {};
      target.XiaomiNasPluginUI[pluginId] = { mount: mountFn };
    } catch {
      // Ignore read-only global realm errors
    }
  }
}

export function isStandaloneWorkbenchDocument(doc?: Document | null): boolean {
  if (!doc || typeof doc.querySelector !== 'function') {
    return false;
  }
  if (doc.querySelector('meta[name="hub-ui-engine"]')) {
    return false;
  }
  // Accept both current plugin-ui-engine and legacy m5c-ui-engine tags across version skew.
  const engine = (
    doc.querySelector<HTMLMetaElement>('meta[name="plugin-ui-engine"]') ??
    doc.querySelector<HTMLMetaElement>('meta[name="m5c-ui-engine"]')
  )?.content?.trim();
  if (engine !== 'react-hyperglass') {
    return false;
  }
  return Boolean(
    doc.querySelector('[data-workbench-root]') ??
      doc.querySelector('[data-m5c-workbench-root]') ??
      doc.getElementById?.('root'),
  );
}

export function createInlineWorkbenchMount(
  meta: StandaloneWorkbenchMeta,
  renderWorkbench: (executionMode: WorkbenchExecutionMode) => React.ReactNode,
): PluginUiMountFn {
  return (
    root: Document | ShadowRoot | HTMLElement,
    context: PluginInlineMountContext = {},
  ): (() => void) => {
    const container =
      root instanceof HTMLElement
        ? root
        : ((root.querySelector('[data-workbench-root]') ??
            root.querySelector('[data-m5c-workbench-root]') ??
            root.querySelector('#root')) as HTMLElement | null);

    if (!container) {
      return () => {};
    }

    const shadowHost =
      typeof ShadowRoot !== 'undefined' && root instanceof ShadowRoot
        ? root
        : (context.shadowHost ?? null);

    const basePath = String(context.basePath ?? '').trim();
    if (basePath) {
      setInlineWorkbenchRuntimeContext(meta.pluginId, {
        pluginId: meta.pluginId,
        basePath,
        marketPath: String(context.marketPath ?? '').trim() || '/',
        sessionToken: String(context.session ?? '').trim(),
        csrfToken: String(context.csrf ?? '').trim(),
        sessionHeaderName: PLUGIN_SESSION_HEADER_MAP[meta.pluginId],
        assetBase: context.assetBase,
      });
    }

    const reactRoot: Root = createRoot(container);
    reactRoot.render(
      <StrictMode>
        <StandaloneEntryRoot
          meta={meta}
          renderWorkbench={renderWorkbench}
          onReturn={context.onReturn}
          themeTarget={shadowHost}
        />
      </StrictMode>,
    );

    return () => {
      setInlineWorkbenchRuntimeContext(meta.pluginId, null);
      reactRoot.unmount();
    };
  };
}

export function mountStandaloneWorkbench(
  meta: StandaloneWorkbenchMeta,
  renderWorkbench: (executionMode: WorkbenchExecutionMode) => React.ReactNode,
): void {
  const inlineMount = createInlineWorkbenchMount(meta, renderWorkbench);
  registerGlobalWorkbenchMount(meta.pluginId, inlineMount);

  if (typeof document === 'undefined' || !isStandaloneWorkbenchDocument(document)) {
    return;
  }
  const container =
    (document.querySelector('[data-workbench-root]') as HTMLElement | null) ??
    (document.querySelector('[data-m5c-workbench-root]') as HTMLElement | null) ??
    document.getElementById('root');
  if (!container) {
    return;
  }
  createRoot(container).render(
    <StrictMode>
      <StandaloneEntryRoot meta={meta} renderWorkbench={renderWorkbench} />
    </StrictMode>,
  );
}
