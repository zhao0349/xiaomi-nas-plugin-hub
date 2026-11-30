import { DownloadWorkbench } from '../workbenches/DownloadWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'motrix',
    label: 'Motrix 下载',
    icon: 'plugin-download',
    iconFile: 'icon.png',
    port: 18123,
  },
  (executionMode) => (
    <DownloadWorkbench
      key={`motrix-${executionMode}`}
      providerId="motrix"
      executionMode={executionMode}
    />
  ),
);
