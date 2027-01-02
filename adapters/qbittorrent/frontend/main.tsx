import { DownloadWorkbench } from '../../../frontend/src/workbenches/DownloadWorkbench';
import { mountStandaloneWorkbench } from '../../../frontend/src/workbenches/WorkbenchShell';
import '../../../frontend/src/workbenches/DownloadWorkbench.css';

mountStandaloneWorkbench(
  {
    pluginId: 'qbittorrent',
    label: 'qBittorrent 下载',
    icon: 'plugin-download',
    port: 18122,
  },
  () => <DownloadWorkbench providerId="qbittorrent" />,
);
