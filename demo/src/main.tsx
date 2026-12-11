import { StrictMode, useState } from 'react';
import { createRoot } from 'react-dom/client';
import '../../frontend/src/index.css';
import '../../frontend/src/components/HubAboutDialog.css';
import '../../frontend/src/components/PluginInstall.css';
import '../../frontend/src/components/MarketSources.css';
import '../../frontend/src/components/DiagnosticsModal.css';
import '../../frontend/src/components/WebAppCards.css';
import '../../frontend/src/components/UpsMonitorConnection.css';
import '../../frontend/src/components/TimePicker.css';
import '../../frontend/src/workbenches/nvr/nvrTimeline.css';
import '../../frontend/src/workbenches/nvr/NvrRecordingsView.css';
import '../../frontend/src/workbenches/nvr/NvrRecordingFilters.css';
import '../../frontend/src/workbenches/nvr/NvrTimeZonePicker.css';
import '../../frontend/src/workbenches/nvr/NvrRecordingRules.css';
import '../../frontend/src/workbenches/nvr/NvrRecordingMode.css';
import './demo.css';
import { DemoApp } from './DemoApp';
import { parseHashRoute } from './routes';
import { DemoBackendRouter } from './mocks/router';
import { installDemoRuntime } from './runtime/installDemoRuntime';
import { HUB_ICON_DATA_URL, PLUGIN_ICON_DATA_URLS } from './shims/demoAssets';

const router = new DemoBackendRouter();

let notifyBridge: ((msg: string) => void) | null = null;

installDemoRuntime({
  router,
  icons: {
    hubIconDataUrl: HUB_ICON_DATA_URL,
    pluginIconDataUrls: PLUGIN_ICON_DATA_URLS,
  },
  onNavigatePlugin: (pluginId) => {
    const nextRoute = parseHashRoute(`#/${pluginId}`);
    if (typeof window !== 'undefined') {
      window.location.hash = `#/${nextRoute}`;
    }
  },
  onDemoNotice: (message) => {
    notifyBridge?.(message);
  },
});

function RootMount() {
  const [externalNotice, setExternalNotice] = useState<string | null>(null);
  notifyBridge = (msg) => setExternalNotice(`${msg} `);
  return <DemoApp router={router} externalNotice={externalNotice} />;
}

const container = document.getElementById('demoRoot') || document.getElementById('root');
if (container) {
  createRoot(container).render(
    <StrictMode>
      <RootMount />
    </StrictMode>,
  );
}
