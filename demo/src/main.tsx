import { StrictMode, useState } from 'react';
import { createRoot } from 'react-dom/client';
import '../../frontend/src/index.css';
import '../../frontend/src/components/AdaptivePicker.css';
import '../../frontend/src/components/SegmentedControl.css';
import '../../frontend/src/components/NotificationBell.css';
import '../../frontend/src/components/FolderBrowserModal.css';
import '../../frontend/src/components/ToastBanner.css';
import '../../frontend/src/components/HyperGlassNumberInput.css';
import '../../frontend/src/components/WorkbenchErrorState.css';
import '../../frontend/src/components/HubStore.css';
import '../../frontend/src/components/HubAboutDialog.css';
import '../../frontend/src/components/UpdateCenterDialog.css';
import '../../frontend/src/components/PluginInstall.css';
import '../../frontend/src/components/MarketSources.css';
import '../../frontend/src/components/DiagnosticsModal.css';
import '../../frontend/src/components/WebAppCards.css';
import '../../frontend/src/components/OfficialAppsMonitor.css';
import '../../adapters/devicemanager/frontend/DeviceManagerApp.css';
import '../../adapters/devicemanager/frontend/components/UpsMonitorConnection.css';
import '../../adapters/dockerctl/frontend/DockerWorkbench.css';
import '../../frontend/src/workbenches/DownloadWorkbench.css';
import '../../frontend/src/components/TimePicker.css';
import '../../adapters/nvr/frontend/components/NvrWorkbench.css';
import '../../adapters/nvr/frontend/components/nvrPlayerControls.css';
import '../../adapters/nvr/frontend/components/nvrTimeline.css';
import '../../adapters/nvr/frontend/components/NvrRecordingsView.css';
import '../../adapters/nvr/frontend/components/NvrRecordingFilters.css';
import '../../adapters/nvr/frontend/components/NvrTimeZonePicker.css';
import '../../adapters/nvr/frontend/components/NvrRecordingRules.css';
import '../../adapters/nvr/frontend/components/NvrRecordingMode.css';
import './demo.css';
import { DemoApp, type DemoNoticeEvent } from './DemoApp';
import { parseHashRoute } from './routes';
import { DemoBackendRouter } from './mocks/router';
import { installDemoRuntime, type DemoWebAppPreview } from './runtime/installDemoRuntime';
import { HUB_ICON_DATA_URL, PLUGIN_ICON_DATA_URLS } from './shims/demoAssets';

const router = new DemoBackendRouter();

let noticeSeq = 0;
let notifyBridge: ((event: DemoNoticeEvent) => void) | null = null;
let previewBridge: ((preview: DemoWebAppPreview | null) => void) | null = null;

installDemoRuntime({
  router,
  icons: {
    hubIconDataUrl: HUB_ICON_DATA_URL,
    pluginIconDataUrls: PLUGIN_ICON_DATA_URLS,
    resolveWebAppIcon: (key) => router.hubStore.getWebAppIconDataUrl(key),
  },
  onNavigatePlugin: (pluginId) => {
    const nextRoute = parseHashRoute(`#/${pluginId}`);
    if (typeof window !== 'undefined') {
      window.location.hash = `#/${nextRoute}`;
    }
  },
  onDemoNotice: (message) => {
    noticeSeq += 1;
    notifyBridge?.({ id: noticeSeq, message });
  },
  onOpenDemoWebApp: (preview) => {
    previewBridge?.(preview);
  },
});

function RootMount() {
  const [externalNotice, setExternalNotice] = useState<DemoNoticeEvent | null>(null);
  const [webAppPreview, setWebAppPreview] = useState<DemoWebAppPreview | null>(null);
  notifyBridge = setExternalNotice;
  previewBridge = setWebAppPreview;
  return (
    <DemoApp
      router={router}
      externalNotice={externalNotice}
      webAppPreview={webAppPreview}
      onCloseWebAppPreview={() => setWebAppPreview(null)}
    />
  );
}

const container = document.getElementById('demoRoot') || document.getElementById('root');
if (container) {
  createRoot(container).render(
    <StrictMode>
      <RootMount />
    </StrictMode>,
  );
}
