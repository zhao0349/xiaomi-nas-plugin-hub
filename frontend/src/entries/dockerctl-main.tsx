import { DockerWorkbench } from '../workbenches/DockerWorkbench';
import { mountStandaloneWorkbench } from '../workbenches/WorkbenchShell';

mountStandaloneWorkbench(
  {
    pluginId: 'dockerctl',
    label: 'Docker 容器管理',
    subtitle: '容器生命周期 · 镜像排序 · Compose 编排与日志审计',
    icon: 'docker-box',
    port: 9302,
  },
  (executionMode) => <DockerWorkbench key={`dockerctl-${executionMode}`} executionMode={executionMode} />,
);
