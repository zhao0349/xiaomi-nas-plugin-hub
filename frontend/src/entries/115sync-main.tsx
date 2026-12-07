import { CloudSyncWorkbench } from '../workbenches/CloudSyncWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: '115sync',
    label: '115 云备份',
    icon: 'plugin-backup',
    port: 18115,
  },
  () => <CloudSyncWorkbench providerId="115sync" />,
);
