import { WebdavWorkbench } from '../workbenches/WebdavWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'webdav',
    label: 'WebDAV 文件桥',
    icon: 'webdav-lock',
    port: 18120,
  },
  (executionMode) => <WebdavWorkbench key={`webdav-${executionMode}`} executionMode={executionMode} />,
);
