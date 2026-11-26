import { PcBackupWorkbench } from '../workbenches/PcBackupWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'pcbackup',
    label: 'PC 增量备份',
    icon: 'pc-sync',
    port: 9303,
  },
  (executionMode) => <PcBackupWorkbench key={`pcbackup-${executionMode}`} executionMode={executionMode} />,
);
