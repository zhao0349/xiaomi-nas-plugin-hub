import { WebdavWorkbench } from '../workbenches/WebdavWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'webdav',
    label: 'WebDAV 同步',
    subtitle: '多连接配置 · 同步方向动态路径对调 · 双层弹窗目录树',
    icon: 'webdav-lock',
    port: 18120,
  },
  (executionMode) => <WebdavWorkbench key={`webdav-${executionMode}`} executionMode={executionMode} />,
);
