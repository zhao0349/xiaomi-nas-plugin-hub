import { SongloftWorkbench } from './SongloftWorkbench';
import { mountStandaloneWorkbench } from '../../../frontend/src/workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'songloft',
    label: '小爱点歌台',
    icon: 'plugin-media',
    port: 18127,
  },
  () => <SongloftWorkbench />,
);
