import { CloudSyncWorkbench } from '../workbenches/CloudSyncWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'aliyundrivesync',
    label: '阿里云盘备份',
    subtitle: 'App ID 先验后存 · 扫码静区 · 账号隔离 · 异常分流恢复',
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
