import { DockerWorkbench } from './DockerWorkbench';
import { mountStandaloneWorkbench } from '../../../frontend/src/workbenches/WorkbenchShell';
import './DockerWorkbench.css';

mountStandaloneWorkbench(
  {
    pluginId: 'dockerctl',
    label: 'Docker 容器管理',
    icon: 'docker-box',
    port: 9302,
  },
  () => <DockerWorkbench />,
);
