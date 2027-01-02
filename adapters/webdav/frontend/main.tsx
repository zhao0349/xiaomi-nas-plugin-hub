import { WebdavWorkbench } from './WebdavWorkbench';
import { mountStandaloneWorkbench } from '../../../frontend/src/workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'webdav',
    label: 'WebDAV 文件桥',
    icon: 'webdav-lock',
    port: 18120,
  },
  () => <WebdavWorkbench />,
);
