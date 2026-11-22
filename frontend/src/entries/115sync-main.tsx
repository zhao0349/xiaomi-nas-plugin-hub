import { CloudSyncWorkbench } from '../workbenches/CloudSyncWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: '115sync',
    label: '115 云备份',
    subtitle: 'App ID 先验后存 · 扫码静区 · 账号隔离 · 双级原地退出确认',
    icon: 'plugin-backup',
    port: 18115,
  },
  (executionMode) => (
    <CloudSyncWorkbench
      key={`115sync-${executionMode}`}
      providerId="115sync"
      executionMode={executionMode}
    />
  ),
);
