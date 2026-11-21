import { PcBackupWorkbench } from '../workbenches/PcBackupWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'pcbackup',
    label: 'PC 增量备份',
    subtitle: '跨端源目录防呆 · 增量快照 · Type B 完成确认进度条',
    icon: 'pc-sync',
    port: 9303,
  },
  (executionMode) => <PcBackupWorkbench key={`pcbackup-${executionMode}`} executionMode={executionMode} />,
);
