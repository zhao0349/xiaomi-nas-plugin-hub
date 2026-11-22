import { DownloadWorkbench } from '../workbenches/DownloadWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'motrix',
    label: 'Motrix 下载',
    subtitle: 'Aria2 多线程 RPC · HyperGlass 双主题桥接 · 分片校验',
    icon: 'plugin-download',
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
