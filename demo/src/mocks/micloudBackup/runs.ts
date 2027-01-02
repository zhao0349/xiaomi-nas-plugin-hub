import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import { queueRebuild } from './rebuild';
import {
  allocateRunId,
  findDemoTaskDirConflict,
  type MiCloudBackupState,
} from './types';

export function handleMiCloudRunRoutes(
  state: MiCloudBackupState,
  req: DemoRequestContext,
): Response | null {
  const p = req.path;
  const m = req.method;

  if (m === 'POST' && (p === '/api/tasks/run' || p === '/api/tasks/retry-failed')) {
    const body = req.bodyJson<{ taskId?: string; retryFailedOnly?: boolean }>();
    const task = state.tasks.find((t) => t.id === body.taskId);
    if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
    const runConflict = findDemoTaskDirConflict(
      state.tasks,
      task.id,
      task.targetDir,
      task.includePrivateAlbum || task.includePrivateNotes ? task.privateEffectivePath : '',
    );
    if (runConflict) {
      return errorResponse(
        `目标目录或私密目录与任务「${runConflict.name}」存在路径重叠，请先调整为独立目录后再运行`,
        409,
        { errorCode: 'TASK_DIR_CONFLICT' },
      );
    }
    if (task.rebuildPending) {
      if (p === '/api/tasks/retry-failed' && body.retryFailedOnly === true) {
        return jsonResponse({
          ok: true,
          queued: false,
          skipped: true,
          rebuildPending: true,
          reason: 'rebuild_pending',
          taskId: task.id,
          mode: 'retry_failed',
        });
      }
      if (task.runtimeState === 'running') {
        return jsonResponse({ ok: true, queued: false, alreadyRunning: true, taskId: task.id });
      }
      if (task.runtimeState === 'queued') {
        return jsonResponse({
          ok: true,
          queued: false,
          alreadyQueued: true,
          queuedMode: 'rebuild_sync',
          taskId: task.id,
        });
      }
      queueRebuild(state, task, { mode: 'rebuild_sync', polls: 0 });
      return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: 'rebuild_sync' });
    }
    const now = Math.floor(Date.now() / 1000);
    task.lastRunAt = now;
    task.lastRunStatus = 'succeeded';
    let retried = 0;
    if (p === '/api/tasks/retry-failed') {
      const previous = state.failedByTask.get(task.id) ?? [];
      const conflicts = previous.filter((item) => item.isRebuildConflict);
      retried = previous.length - conflicts.length;
      state.failedByTask.set(task.id, conflicts);
      task.failedCount = conflicts.length;
      task.lastRunMessage = '普通失败项重试完成';
    } else {
      task.syncedCount += 3;
      task.lastRunMessage = '备份完成：新增 3，跳过 12';
    }
    state.runs.unshift({
      runId: allocateRunId(state),
      taskId: task.id,
      accountId: task.accountId,
      taskName: task.name,
      triggerType: p.includes('retry') ? 'retry' : 'manual',
      status: 'succeeded',
      startedAt: now - 5,
      finishedAt: now,
      downloadedCount: p.includes('retry') ? retried : 3,
      skippedCount: p.includes('retry') ? 0 : 12,
      failedCount: 0,
      bytesTransferred: 18 * 1024 * 1024,
      message: task.lastRunMessage,
    });
    if (state.runs.length > state.runHistoryLimit) {
      state.runs.length = state.runHistoryLimit;
    }
    return jsonResponse({
      ok: true,
      queued: true,
      taskId: task.id,
      mode: p === '/api/tasks/retry-failed' ? 'retry_failed' : 'sync',
    });
  }

  if (m === 'POST' && p === '/api/tasks/stop') {
    const { taskId } = req.bodyJson<{ taskId?: string }>();
    const task = state.tasks.find((t) => t.id === taskId);
    if (task && state.rebuildJobs.delete(task.id)) {
      task.runtimeState = 'idle';
      task.progress = null;
      task.lastRunStatus = 'cancelled';
      task.lastRunMessage = '已停止任务，已完成的文件将保留';
    }
    return jsonResponse({ ok: true, stopped: true });
  }

  if (m === 'GET' && p === '/api/tasks/failed') {
    const taskId = req.searchParams.get('taskId') || '';
    const rawOffset = (req.searchParams.get('offset') ?? '0').trim();
    const offset = Number(rawOffset);
    if (!/^[+-]?\d+$/.test(rawOffset) || !Number.isInteger(offset) || offset < 0 || offset > 2 ** 31 - 1) {
      return errorResponse('失败项页码参数无效', 400, { errorCode: 'INVALID_REQUEST' });
    }
    if (!state.tasks.some((t) => t.id === taskId)) {
      return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
    }
    const failures = state.failedByTask.get(taskId) || [];
    const conflictCount = failures.filter((item) => item.isRebuildConflict).length;
    const items = [...failures]
      .sort(
        (a, b) =>
          Number(!!b.isRebuildConflict) - Number(!!a.isRebuildConflict) ||
          Number(b.updatedAt) - Number(a.updatedAt) ||
          (String(a.itemId) < String(b.itemId) ? -1 : String(a.itemId) > String(b.itemId) ? 1 : 0),
      )
      .slice(offset, offset + 200)
      .map((item) => ({ isRebuildConflict: false, ...item }));
    const next = offset + items.length;
    return jsonResponse({
      ok: true,
      taskId,
      conflictCount,
      ordinaryCount: failures.length - conflictCount,
      items,
      offset,
      nextOffset: items.length && next < failures.length ? next : null,
    });
  }

  if (m === 'POST' && p === '/api/tasks/clear-failed') {
    const body = req.bodyJson<{ taskId?: string }>();
    const failures = state.failedByTask.get(body.taskId ?? '') ?? [];
    const conflicts = failures.filter((item) => item.isRebuildConflict);
    const cleared = failures.length - conflicts.length;
    if (body.taskId) {
      state.failedByTask.set(body.taskId, conflicts);
      const task = state.tasks.find((t) => t.id === body.taskId);
      if (task) task.failedCount = conflicts.length;
    }
    return jsonResponse({ ok: true, cleared });
  }

  if (m === 'GET' && p === '/api/runs') {
    const taskId = (req.searchParams.get('taskId') || '').trim();
    const rawLimit = (req.searchParams.get('limit') || '').trim();
    const limit = /^[-+]?\d+$/.test(rawLimit)
      ? Math.max(1, Math.min(Number(rawLimit), 200))
      : state.runHistoryLimit;
    return jsonResponse({
      ok: true,
      runs: (taskId ? state.runs.filter((run) => run.taskId === taskId) : state.runs).slice(0, limit),
      runHistoryLimit: state.runHistoryLimit,
    });
  }

  if (m === 'POST' && p === '/api/runs/settings') {
    const body = req.bodyJson<{ limit?: unknown }>();
    const raw = body.limit;
    if (typeof raw !== 'number' || (raw !== 30 && raw !== 50 && raw !== 100)) {
      return errorResponse('运行记录保留条数仅支持 30、50 或 100', 400, {
        errorCode: 'INVALID_RUN_HISTORY_LIMIT',
      });
    }
    state.runHistoryLimit = raw;
    const deletedCount = Math.max(0, state.runs.length - raw);
    if (state.runs.length > raw) {
      state.runs.length = raw;
    }
    return jsonResponse({
      ok: true,
      runHistoryLimit: state.runHistoryLimit,
      deletedCount,
      recentRuns: state.runs.slice(0, state.runHistoryLimit),
    });
  }

  return null;
}
