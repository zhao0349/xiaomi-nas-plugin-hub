import { DownloadWorkbench } from '../workbenches/DownloadWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'qbittorrent',
    label: 'qBittorrent 下载',
    subtitle: 'BT/PT 磁力种子队列 · 1-Tap 状态筛选 · 步进限速控制',
    icon: 'plugin-download',
    port: 18122,
  },
  (executionMode) => (
    <DownloadWorkbench
      key={`qbittorrent-${executionMode}`}
      providerId="qbittorrent"
      executionMode={executionMode}
    />
  ),
);
