import { SongloftWorkbench } from '../workbenches/SongloftWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'songloft',
    label: '小爱点歌台',
    icon: 'plugin-media',
    port: 18127,
  },
  (executionMode) => executionMode === 'live'
    ? <SongloftWorkbench />
    : <p className="hg-modal-info-box">切换到真实设备模式后，可以选择曲库并绑定小爱音箱。</p>,
);
