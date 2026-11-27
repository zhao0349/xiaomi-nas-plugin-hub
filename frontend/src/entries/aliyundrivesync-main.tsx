import { CloudSyncWorkbench } from '../workbenches/CloudSyncWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'aliyundrivesync',
    label: '阿里云盘备份',
    icon: 'plugin-backup',
    port: 18117,
  },
  (executionMode) => (
    <CloudSyncWorkbench
      key={`aliyundrivesync-${executionMode}`}
      providerId="aliyundrivesync"
      executionMode={executionMode}
    />
  ),
);
