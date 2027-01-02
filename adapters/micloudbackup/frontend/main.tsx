import { MiCloudBackupWorkbench } from './MiCloudBackupWorkbench';
import { mountStandaloneWorkbench } from '../../../frontend/src/workbenches/WorkbenchShell';
import '../../../frontend/src/components/TimePicker.css';

mountStandaloneWorkbench(
  {
    pluginId: 'micloudbackup',
    label: '小米云备份',
    icon: 'plugin-backup',
    port: 18128,
  },
  () => <MiCloudBackupWorkbench />,
);
