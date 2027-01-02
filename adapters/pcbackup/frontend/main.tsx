import { PcBackupWorkbench } from './PcBackupWorkbench';
import { mountStandaloneWorkbench } from '../../../frontend/src/workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'pcbackup',
    label: 'PC 增量备份',
    icon: 'pc-sync',
    port: 9303,
  },
  () => <PcBackupWorkbench />,
);
