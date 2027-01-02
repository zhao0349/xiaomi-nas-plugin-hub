import { runStatusMeta } from './recoveryGuidance';
import { type MiCloudTaskSummary } from './types';

export function TaskRunStatus({ task, onInspect }: {
  task: Pick<MiCloudTaskSummary, 'id' | 'runtimeState' | 'lastRunStatus' | 'failedCount'>;
  onInspect: (taskId: string) => void;
}) {
  const idle = task.runtimeState === 'idle';
  const status = runStatusMeta(idle ? task.lastRunStatus : task.runtimeState);
  return (
    <>
      <span className={`mcb-badge mcb-badge-${status.tone}`}>
        {idle && task.lastRunStatus === 'succeeded' && task.failedCount > 0 ? '上次运行成功' : status.label}
      </span>
      {task.failedCount > 0 && (
        <button type="button" className="hg-btn hg-btn-sm hg-btn-danger-subtle"
          id={`mcb-failed-btn-${task.id}`} data-testid={`mcb-failed-btn-${task.id}`}
          onClick={() => onInspect(task.id)}>
          查看失败项（{task.failedCount} 项待处理）
        </button>
      )}
    </>
  );
}
