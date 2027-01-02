import type {
  DeveloperModeState,
  DeveloperModeStatus,
} from '../../../frontend/src/lib/developerModeState';
import type { CatalogPackage } from '../../../frontend/src/lib/pluginCardState';
import type { WebAppCardItem } from '../../../frontend/src/lib/webApps';
import { errorResponse, type DemoEndpointHandler, type DemoRequestContext } from './types';
import {
  approveDeveloperModeForDemo,
  createDisabledDeveloperMode,
  handleAuthRoutes,
  handleDeveloperModeRoutes,
  liveDeveloperMode,
  setDeveloperMode,
} from './hubStore/developerMode';
import { handleDiagnosticsRoutes } from './hubStore/diagnostics';
import {
  buildInitialAutoUpdateHistory,
  buildInitialOfficialApps,
  buildInitialPackages,
  buildInitialSources,
  buildInitialWebApps,
} from './hubStore/fixtures';
import {
  handleNotificationRoutes,
  removePluginNotification,
  upsertDemoNotification,
} from './hubStore/notifications';
import { handlePackageRoutes } from './hubStore/packages';
import type { HubStoreState } from './hubStore/types';
import { handleUpdatesAndSourcesRoutes } from './hubStore/updatesAndSources';
import { handleWebAppRoutes } from './hubStore/webApps';

export class HubStoreMock implements DemoEndpointHandler {
  private readonly state: HubStoreState;

  constructor() {
    this.state = {
      authenticated: true,
      authUserId: 'u10001',
      authTokenSeq: 0,
      authConfigCorrupted: false,
      packages: [],
      officialApps: [],
      cacheClearedByPlugin: new Set(),
      serviceStatusByPlugin: new Map(),
      logSettings: { level: 'INFO', maxFileMiB: 1 },
      hubVersion: '1.6.1',
      hubLatestVersion: '1.6.2',
      lastUpdateCheckAt: Math.floor(Date.now() / 1000) - 600,
      updateIgnores: new Map(),
      batchUpdate: null,
      batchTimer: null,
      autoUpdateConfig: {
        autoUpdateHub: false,
        autoUpdatePlugins: false,
        includeThirdPartySources: false,
      },
      autoUpdateHistory: buildInitialAutoUpdateHistory(),
      developerMode: createDisabledDeveloperMode(0),
      developerModeListeners: new Set(),
      sources: [],
      pendingPreviewCandidate: null,
      manualUploadPreview: null,
      webApps: [],
      webAppIcons: new Map(),
      nextWebAppId: 12003,
      webAppReservedPorts: [18119, 18443, 18080, 9302, 18124, 18127, 9303, 18120, 18123],
      notifications: new Map(),
      notificationSeq: 0,
    };
    this.reset();
  }

  reset(): void {
    const nowMs = Date.now();
    this.state.authenticated = true;
    this.state.authUserId = 'u10001';
    this.state.authTokenSeq = 0;
    this.state.authConfigCorrupted = false;
    this.state.packages = buildInitialPackages(nowMs);
    this.state.officialApps = buildInitialOfficialApps();
    this.state.cacheClearedByPlugin.clear();
    this.state.serviceStatusByPlugin.clear();
    if (this.state.batchTimer !== null) {
      clearTimeout(this.state.batchTimer);
      this.state.batchTimer = null;
    }
    this.state.logSettings = { level: 'INFO', maxFileMiB: 1 };
    this.state.hubVersion = '1.6.1';
    this.state.hubLatestVersion = '1.6.2';
    this.state.lastUpdateCheckAt = Math.floor(nowMs / 1000) - 600;
    this.state.updateIgnores.clear();
    this.state.batchUpdate = null;
    this.state.autoUpdateConfig = {
      autoUpdateHub: false,
      autoUpdatePlugins: false,
      includeThirdPartySources: false,
    };
    setDeveloperMode(this.state, createDisabledDeveloperMode(nowMs));
    this.state.sources = buildInitialSources();
    this.state.pendingPreviewCandidate = null;
    this.state.manualUploadPreview = null;
    this.state.webApps = buildInitialWebApps(nowMs);
    this.state.webAppIcons.clear();
    this.state.nextWebAppId = 12003;
    this.state.notifications.clear();
    this.state.notificationSeq = 0;
  }

  publishPluginNotification(payload: Record<string, unknown>): void {
    upsertDemoNotification(this.state, payload, Date.now());
  }

  removePluginNotification(id: string, owner: string): boolean {
    return removePluginNotification(this.state, id, owner);
  }

  setAuthConfigCorrupted(corrupted: boolean): void {
    this.state.authConfigCorrupted = Boolean(corrupted);
  }

  getCatalogPackages(): readonly CatalogPackage[] {
    return this.state.packages;
  }

  getWebApps(): readonly WebAppCardItem[] {
    return this.state.webApps;
  }

  getWebAppIconDataUrl(key: string): string | null {
    const raw = this.state.webAppIcons.get(key);
    return raw ? `data:image/png;base64,${raw}` : null;
  }

  getDeveloperModeState(): DeveloperModeState {
    return liveDeveloperMode(this.state).state;
  }

  subscribeDeveloperMode(listener: (state: DeveloperModeState) => void): () => void {
    this.state.developerModeListeners.add(listener);
    return () => {
      this.state.developerModeListeners.delete(listener);
    };
  }

  approveDeveloperModeForDemo(): DeveloperModeStatus {
    return approveDeveloperModeForDemo(this.state);
  }

  handle(req: DemoRequestContext): Response {
    const res =
      handleAuthRoutes(this.state, req) ??
      handleNotificationRoutes(this.state, req) ??
      handlePackageRoutes(this.state, req) ??
      handleDiagnosticsRoutes(this.state, req) ??
      handleUpdatesAndSourcesRoutes(this.state, req) ??
      handleDeveloperModeRoutes(this.state, req) ??
      handleWebAppRoutes(this.state, req);
    if (res) return res;
    return errorResponse(`Unsupported hub endpoint: ${req.method} ${req.path}`, 404);
  }
}
