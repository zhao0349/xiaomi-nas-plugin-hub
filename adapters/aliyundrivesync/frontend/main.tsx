import { CloudSyncWorkbench } from '../../../frontend/src/workbenches/CloudSyncWorkbench';
import { mountStandaloneWorkbench } from '../../../frontend/src/workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'aliyundrivesync',
    label: '阿里云盘备份',
    icon: 'plugin-backup',
    port: 18117,
  },
  () => <CloudSyncWorkbench providerId="aliyundrivesync" />,
);
