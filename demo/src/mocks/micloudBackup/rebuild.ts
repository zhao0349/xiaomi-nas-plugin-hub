import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import { saveDemoTask } from './tasks';
import {
  allocateRunId,
  decorateDemoTask,
  type MiCloudBackupState,
  type MockTask,
  type RebuildDecision,
  type RebuildJob,
} from './types';

export function queueRebuild(state: MiCloudBackupState, task: MockTask, job: RebuildJob): void {
  task.runtimeState = 'queued';
  task.progress = null;
  state.rebuildJobs.set(task.id, job);
}

// Advance deterministic demo jobs when the same task-list poll used by the
// real workbench arrives. No local filesystem or cloud data is involved.
export function advanceRebuild(state: MiCloudBackupState): void {
  const entry = state.rebuildJobs.entries().next().value;
  if (!entry) return;
  const [taskId, job] = entry;
  const task = state.tasks.find((t) => t.id === taskId);
  if (!task) {
    state.rebuildJobs.delete(taskId);
    return;
  }
  if (state.tasks.some((t) => t.id !== taskId && t.runtimeState === 'running')) return;
  const cloudEntries = state.rebuildEntries.filter((sample) => sample.status !== 'local_only');
  const totalItems = job.mode === 'rebuild_sync' ? cloudEntries.length : (job.actions?.size ?? 0);
  task.runtimeState = 'running';
  if (++job.polls < 3) {
    const processed = Math.min(totalItems, job.polls * Math.ceil(totalItems / 2));
    const checked = cloudEntries.slice(0, processed);
    const reused = job.mode === 'rebuild_sync' ? checked.filter((sample) => sample.status === 'identical').length : 0;
    const downloaded =
      job.mode === 'rebuild_sync' ? checked.filter((sample) => sample.status === 'cloud_only').length : 0;
    const conflicts = job.mode === 'rebuild_sync' ? processed - reused - downloaded : 0;
    const localOnlyPhase = job.mode === 'rebuild_sync' && job.polls === 2;
    const current =
      job.mode === 'resolve_conflicts'
        ? state.failedByTask.get(task.id)?.filter((item) => job.actions?.has(String(item.itemId)))[processed - 1]?.fileName
        : cloudEntries[processed - 1]?.relPath;
    task.progress = {
      mode: job.mode,
      phase: localOnlyPhase ? 'local_only' : job.mode === 'resolve_conflicts' ? 'resolve_conflicts' : 'rebuilding',
      currentFile: !localOnlyPhase && typeof current === 'string' ? (current.split('/').at(-1) ?? '') : '',
      ...(localOnlyPhase ? {} : { processed, totalItems }),
      downloaded,
      skipped: reused,
      failed: conflicts,
      bytes: 0,
      reused,
      conflicts,
      percent: localOnlyPhase ? null : totalItems ? Math.round((processed / totalItems) * 100) : 100,
    };
    return;
  }
  const now = Math.floor(Date.now() / 1000);
  const runId = allocateRunId(state);
  let downloaded = 0;
  let skipped = 0;
  let reportPath: string | null = null;
  let failures = state.failedByTask.get(task.id) ?? [];
  if (job.mode === 'rebuild_sync') {
    // Same fixture for each backup type, with a separate private-root sample
    // where enabled. Different/unknown/type-conflict items await user choice.
    failures = failures.filter((item) => !item.isRebuildConflict);
    const localOnly: string[] = [];
    for (const [i, sample] of state.rebuildEntries.entries()) {
      if (sample.status === 'identical') {
        skipped++;
        continue;
      }
      if (sample.status === 'cloud_only') {
        downloaded++;
        continue;
      }
      if (sample.status === 'local_only') {
        localOnly.push(`${task.targetDir}/${sample.relPath}`);
        if (task.privateEffectivePath) localOnly.push(`${task.privateEffectivePath}/${sample.relPath}`);
        continue;
      }
      failures.push({
        itemId: `demo-rebuild-${i}`,
        albumId: '',
        isShared: false,
        fileName: sample.relPath.split('/').at(-1),
        relPath: sample.relPath,
        errorCode:
          sample.status === 'different'
            ? 'REBUILD_CONFLICT'
            : sample.status === 'unknown'
              ? 'REBUILD_UNKNOWN_DIGEST'
              : 'REBUILD_TYPE_CONFLICT',
        errorMessage: sample.reason ?? '现有文件需要确认处理方式',
        attempts: 1,
        updatedAt: now,
        isRebuildConflict: true,
        allowedDecisions: sample.allowedDecisions ?? ['keep_local'],
      });
    }
    if (localOnly.length) {
      const stamp = new Date(now * 1000).toISOString().replace(/[-:]/g, '').replace('T', '-').slice(0, 15);
      reportPath = `${task.targetDir}/_history/rebuild-local-only-${stamp}.txt`;
      state.rebuildReports.set(runId, localOnly.join('\n') + '\n');
      state.onNotify?.({
        id: `micloudbackup:task:${task.id}:local-only`,
        ownerPluginId: 'micloudbackup',
        ownerLabel: '小米云备份',
        title: '原位重建文件清单',
        status: 'succeeded',
        stage: '发现仅本地文件',
        progressMode: 'determinate',
        percent: 100,
        detail: `任务‘${task.name}’重建时发现一些存在于本地，但不包含在云端的文件，可前往‘${reportPath}’查看文件清单。`,
      });
    }
    task.rebuildPending = false;
  } else {
    failures = failures.filter((item) => {
      const action = item.isRebuildConflict ? job.actions?.get(String(item.itemId)) : undefined;
      if (!action) return true;
      if (action === 'keep_local') skipped++;
      else downloaded++;
      return false;
    });
  }
  state.failedByTask.set(task.id, failures);
  task.syncedCount += downloaded + (job.mode === 'rebuild_sync' ? skipped : 0);
  task.failedCount = failures.length;
  task.runtimeState = 'idle';
  task.progress = null;
  task.lastRunAt = now;
  const runConflicts = job.mode === 'rebuild_sync' ? failures.filter((item) => item.isRebuildConflict).length : 0;
  task.lastRunStatus = runConflicts ? 'partial' : 'succeeded';
  task.lastRunMessage =
    job.mode === 'rebuild_sync'
      ? `重建同步完成：新增 ${downloaded}，已复用 ${skipped}，待处理冲突 ${runConflicts}，其他失败 0`
      : `冲突处理完成：已处理 ${downloaded + skipped} 项`;
  state.runs.unshift({
    runId,
    taskId: task.id,
    accountId: task.accountId,
    taskName: task.name,
    triggerType: job.mode === 'rebuild_sync' ? 'rebuild' : 'resolve_conflicts',
    status: task.lastRunStatus,
    startedAt: now - 5,
    finishedAt: now,
    downloadedCount: downloaded,
    skippedCount: skipped,
    failedCount: runConflicts,
    bytesTransferred: 0,
    message: task.lastRunMessage,
    localOnlyReportPath: reportPath,
  });
  state.runs.length = Math.min(state.runs.length, state.runHistoryLimit);
  state.rebuildJobs.delete(taskId);
}

export async function handleMiCloudRebuildRoutes(
  state: MiCloudBackupState,
  req: DemoRequestContext,
): Promise<Response | null> {
  const p = req.path;
  const m = req.method;

  if (m === 'POST' && p === '/api/tasks/rebuild/start') {
    const config = req.bodyJson<Record<string, unknown>>();
    const account = state.accounts.find((a) => a.accountId === config.accountId && a.status === 'ok');
    if (
      !account ||
      config.id ||
      !['gallery', 'recorder', 'drive', 'note', 'contact', 'sms', 'calllog'].includes(String(config.taskType))
    ) {
      return errorResponse('重建需要已连接的账号和有效的新任务配置', 409, { errorCode: 'REBUILD_UNSUPPORTED' });
    }
    const response = saveDemoTask(state, { ...req, path: '/api/tasks/save' }, 'rebuild');
    if (!response.ok) return response;
    const saved = (await response.json()) as { task: MockTask; privateEffectivePath: string; cursorReset: boolean };
    const task = state.tasks.find((t) => t.id === saved.task.id)!;
    task.rebuildPending = true;
    queueRebuild(state, task, { mode: 'rebuild_sync', polls: 0 });
    return jsonResponse({
      ...saved,
      task: decorateDemoTask(task, state.tasks),
      queued: true,
      taskId: task.id,
      mode: 'rebuild_sync',
    });
  }

  if (m === 'POST' && p === '/api/tasks/resolve-conflicts') {
    const body = req.bodyJson<{
      taskId?: string;
      defaultAction?: RebuildDecision;
      actions?: Array<{ itemId: string; action: RebuildDecision }>;
    }>();
    const task = state.tasks.find((t) => t.id === body.taskId);
    if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
    if (task.rebuildPending) return errorResponse('请先完成原位重建', 409, { errorCode: 'REBUILD_PENDING' });
    const failures = (state.failedByTask.get(task.id) ?? []).filter((row) => row.isRebuildConflict);
    const actions = new Map<string, RebuildDecision>();
    const explicit = body.actions ?? [];
    if (body.defaultAction !== undefined && !['keep_cloud', 'keep_local', 'keep_both'].includes(body.defaultAction)) {
      return errorResponse('无效的冲突处理方式', 400);
    }
    if (!Array.isArray(explicit) || explicit.length > 2000) return errorResponse('无效的冲突处理清单', 400);
    for (const choice of explicit) {
      const item = failures.find((row) => row.itemId === choice?.itemId);
      if (!item || actions.has(choice.itemId) || !(item.allowedDecisions as RebuildDecision[]).includes(choice.action)) {
        return errorResponse('无效的冲突处理项目', 400);
      }
      actions.set(choice.itemId, choice.action);
    }
    for (const item of failures) {
      const id = String(item.itemId);
      const choice = actions.get(id) ?? body.defaultAction;
      if (!choice) continue;
      if (!(item.allowedDecisions as RebuildDecision[]).includes(choice)) {
        return errorResponse('无效的冲突处理方式', 400);
      }
      actions.set(id, choice);
    }
    if (!actions.size) return errorResponse('请选择冲突处理方式', 400);
    if (task.runtimeState === 'running') {
      return jsonResponse({ ok: true, queued: false, alreadyRunning: true, taskId: task.id });
    }
    if (task.runtimeState === 'queued') {
      return jsonResponse({
        ok: true,
        queued: false,
        alreadyQueued: true,
        queuedMode: state.rebuildJobs.get(task.id)?.mode ?? 'sync',
        taskId: task.id,
      });
    }
    queueRebuild(state, task, { mode: 'resolve_conflicts', actions, polls: 0 });
    return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: 'resolve_conflicts' });
  }

  if (m === 'GET' && p === '/api/tasks/rebuild-report') {
    const taskId = req.searchParams.get('taskId');
    const runId = req.searchParams.get('runId') ?? '';
    const task = state.tasks.find((t) => t.id === taskId);
    const run = state.runs.find((row) => row.taskId === taskId && row.runId === runId);
    const report = state.rebuildReports.get(runId);
    if (!task || !String(run?.localOnlyReportPath ?? '').startsWith(task.targetDir + '/_history/') || report === undefined) {
      return errorResponse('重建清单不存在', 404);
    }
    return new Response(report, {
      headers: {
        'Content-Type': 'text/plain; charset=utf-8',
        'Content-Disposition': `attachment; filename="${String(run?.localOnlyReportPath).split('/').at(-1)}"`,
      },
    });
  }

  return null;
}
