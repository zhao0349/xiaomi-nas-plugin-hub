import { DockerWorkbench } from '../workbenches/DockerWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';
import '../workbenches/DockerWorkbench.css';

mountStandaloneWorkbench(
  {
    pluginId: 'dockerctl',
    label: 'Docker 容器管理',
    icon: 'docker-box',
    port: 9302,
  },
  () => <DockerWorkbench />,
);
