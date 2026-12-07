import { DownloadWorkbench } from '../workbenches/DownloadWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'qbittorrent',
    label: 'qBittorrent 下载',
    icon: 'plugin-download',
    port: 18122,
  },
  () => <DownloadWorkbench providerId="qbittorrent" />,
);
