import { MiCloudBackupWorkbench } from '../workbenches/MiCloudBackupWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';
import '../components/TimePicker.css';

mountStandaloneWorkbench(
  {
    pluginId: 'micloudbackup',
    label: '小米云备份',
    icon: 'plugin-backup',
    port: 18128,
  },
  () => <MiCloudBackupWorkbench />,
);
