import { DownloadWorkbench } from '../../../frontend/src/workbenches/DownloadWorkbench';
import { mountStandaloneWorkbench } from '../../../frontend/src/workbenches/WorkbenchShell';
import '../../../frontend/src/workbenches/DownloadWorkbench.css';

mountStandaloneWorkbench(
  {
    pluginId: 'motrix',
    label: 'Motrix 下载',
    icon: 'plugin-download',
    iconFile: 'icon.png',
    port: 18123,
  },
  () => <DownloadWorkbench providerId="motrix" />,
);
