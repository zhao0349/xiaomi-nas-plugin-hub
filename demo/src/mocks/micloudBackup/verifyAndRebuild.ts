import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import {
  decorateDemoTask,
  findDemoDirConflict,
  type MockAccount,
  type MockTask,
  type RebuildDecision,
  type RebuildEntry,
  type RebuildJob,
} from './fixtures';

export interface VerifyAndRebuildContext {
  accounts: MockAccount[];
  tasks: MockTask[];
  runs: Array<Record<string, unknown>>;
  runHistoryLimit: number;
  failedByTask: Map<string, Array<Record<string, unknown>>>;
  allocateRunId: () => string;
  saveTaskForRebuild: (req: DemoRequestContext) => Promise<Response>;
  onNotify?: (payload: Record<string, unknown>) => void;
}

export class MiCloudBackupVerifyAndRebuildHandler {
  private verifyReports = new Map<string, Record<string, unknown>>();
  private rebuildJobs = new Map<string, RebuildJob>();
  private rebuildReports = new Map<string, string>();

  constructor(private readonly rebuildEntries: readonly RebuildEntry[]) {}

  reset(): void {
    this.verifyReports.clear();
    this.rebuildJobs.clear();
    this.rebuildReports.clear();
  }

  clearTaskRecords(taskId: string, retainedRunIds: Set<unknown>): void {
    this.verifyReports.delete(taskId);
    this.rebuildJobs.delete(taskId);
    for (const runId of this.rebuildReports.keys()) {
      if (!retainedRunIds.has(runId)) this.rebuildReports.delete(runId);
    }
  }

  queueRebuild(task: MockTask, job: RebuildJob): void {
    task.runtimeState = 'queued';
    task.progress = null;
    this.rebuildJobs.set(task.id, job);
  }

  cancelRebuild(taskId: string): boolean {
    return this.rebuildJobs.delete(taskId);
  }

  // Advance deterministic demo jobs when the same task-list poll used by the
  // real workbench arrives. No local filesystem or cloud data is involved.
  advanceRebuild(ctx: VerifyAndRebuildContext): void {
    const entry = this.rebuildJobs.entries().next().value;
    if (!entry) return;
    const [taskId, job] = entry;
    const task = ctx.tasks.find((t) => t.id === taskId);
    if (!task) {
      this.rebuildJobs.delete(taskId);
      return;
    }
    if (ctx.tasks.some((t) => t.id !== taskId && t.runtimeState === 'running')) return;
    const cloudEntries = this.rebuildEntries.filter((sample) => sample.status !== 'local_only');
    const totalItems = job.mode === 'rebuild_sync' ? cloudEntries.length : (job.actions?.size ?? 0);
    task.runtimeState = 'running';
    if (++job.polls < 3) {
      const processed = Math.min(totalItems, job.polls * Math.ceil(totalItems / 2));
      const checked = cloudEntries.slice(0, processed);
      const reused =
        job.mode === 'rebuild_sync' ? checked.filter((sample) => sample.status === 'identical').length : 0;
      const downloaded =
        job.mode === 'rebuild_sync' ? checked.filter((sample) => sample.status === 'cloud_only').length : 0;
      const conflicts = job.mode === 'rebuild_sync' ? processed - reused - downloaded : 0;
      const localOnlyPhase = job.mode === 'rebuild_sync' && job.polls === 2;
      const current =
        job.mode === 'resolve_conflicts'
          ? ctx.failedByTask
              .get(task.id)
              ?.filter((item) => job.actions?.has(String(item.itemId)))[processed - 1]?.fileName
          : cloudEntries[processed - 1]?.relPath;
      task.progress = {
        mode: job.mode,
        phase: localOnlyPhase
          ? 'local_only'
          : job.mode === 'resolve_conflicts'
            ? 'resolve_conflicts'
            : 'rebuilding',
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
    const runId = ctx.allocateRunId();
    let downloaded = 0;
    let skipped = 0;
    let reportPath: string | null = null;
    let failures = ctx.failedByTask.get(task.id) ?? [];
    if (job.mode === 'rebuild_sync') {
      // Same fixture for each backup type, with a separate private-root sample
      // where enabled. Different/unknown/type-conflict items await user choice.
      failures = failures.filter((item) => !item.isRebuildConflict);
      const localOnly: string[] = [];
      for (const [i, sample] of this.rebuildEntries.entries()) {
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
        this.rebuildReports.set(runId, localOnly.join('\n') + '\n');
        ctx.onNotify?.({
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
    ctx.failedByTask.set(task.id, failures);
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
    ctx.runs.unshift({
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
    ctx.runs.length = Math.min(ctx.runs.length, ctx.runHistoryLimit);
    this.rebuildJobs.delete(taskId);
  }

  async handle(req: DemoRequestContext, ctx: VerifyAndRebuildContext): Promise<Response | null> {
    const p = req.path;
    const m = req.method;

    if (m === 'POST' && p === '/api/tasks/rebuild/start') {
      const config = req.bodyJson<Record<string, unknown>>();
      const account = ctx.accounts.find((a) => a.accountId === config.accountId && a.status === 'ok');
      if (
        !account ||
        config.id ||
        !['gallery', 'recorder', 'drive', 'note', 'contact', 'sms', 'calllog'].includes(String(config.taskType))
      ) {
        return errorResponse('重建需要已连接的账号和有效的新任务配置', 409, { errorCode: 'REBUILD_UNSUPPORTED' });
      }
      const response = await ctx.saveTaskForRebuild({ ...req, path: '/api/tasks/save' });
      if (!response.ok) return response;
      const saved = (await response.json()) as {
        task: MockTask;
        privateEffectivePath: string;
        cursorReset: boolean;
      };
      const task = ctx.tasks.find((t) => t.id === saved.task.id)!;
      task.rebuildPending = true;
      this.queueRebuild(task, { mode: 'rebuild_sync', polls: 0 });
      return jsonResponse({
        ...saved,
        task: decorateDemoTask(task, ctx.tasks),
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
      const task = ctx.tasks.find((t) => t.id === body.taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      if (task.rebuildPending) return errorResponse('请先完成原位重建', 409, { errorCode: 'REBUILD_PENDING' });
      const failures = (ctx.failedByTask.get(task.id) ?? []).filter((row) => row.isRebuildConflict);
      const actions = new Map<string, RebuildDecision>();
      const explicit = body.actions ?? [];
      if (
        body.defaultAction !== undefined &&
        !['keep_cloud', 'keep_local', 'keep_both'].includes(body.defaultAction)
      ) {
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
          queuedMode: this.rebuildJobs.get(task.id)?.mode ?? 'sync',
          taskId: task.id,
        });
      }
      this.queueRebuild(task, { mode: 'resolve_conflicts', actions, polls: 0 });
      return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: 'resolve_conflicts' });
    }

    if (m === 'GET' && p === '/api/tasks/rebuild-report') {
      const taskId = req.searchParams.get('taskId');
      const runId = req.searchParams.get('runId') ?? '';
      const task = ctx.tasks.find((t) => t.id === taskId);
      const run = ctx.runs.find((row) => row.taskId === taskId && row.runId === runId);
      const report = this.rebuildReports.get(runId);
      if (
        !task ||
        !String(run?.localOnlyReportPath ?? '').startsWith(task.targetDir + '/_history/') ||
        report === undefined
      ) {
        return errorResponse('重建清单不存在', 404);
      }
      return new Response(report, {
        headers: {
          'Content-Type': 'text/plain; charset=utf-8',
          'Content-Disposition': `attachment; filename="${String(run?.localOnlyReportPath).split('/').at(-1)}"`,
        },
      });
    }

    if (m === 'POST' && p === '/api/tasks/verify') {
      const body = req.bodyJson<{ taskId?: string; mode?: string }>();
      const task = ctx.tasks.find((t) => t.id === body.taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      const mode = body.mode === 'deep' ? 'deep' : 'quick';
      const now = Math.floor(Date.now() / 1000);
      const sampleItems =
        task.taskType === 'recorder'
          ? [
              {
                itemId: 'demo_rec_miss_1',
                albumId: 'phonecall',
                isShared: false,
                fileName: '演示联系人_20261201101500.mp3',
                relPath: '通话录音/2026-12/演示联系人_20261201101500.mp3',
                logicalPath: `${task.targetDir}/通话录音/2026-12/演示联系人_20261201101500.mp3`,
                status: 'missing',
                expectedSize: 512000,
                actualSize: null,
                suspectedCorrupted: false,
                defaultAction: 'redownload',
              },
              {
                itemId: 'demo_rec_del_1',
                albumId: 'recorder',
                isShared: false,
                fileName: '会议纪要_20261118.m4a',
                relPath: '普通录音/2026-11/会议纪要_20261118.m4a',
                logicalPath: `${task.targetDir}/普通录音/2026-11/会议纪要_20261118.m4a`,
                status: 'size_mismatch',
                expectedSize: 2048000,
                actualSize: 1024000,
                suspectedCorrupted: false,
                cloudDeleted: true,
                error: '云端录音已删除（50202），无法补拉；本地文件已保留',
                defaultAction: 'skip',
              },
            ]
          : task.taskType === 'drive'
            ? [
                {
                  itemId: 'demo_drv_miss_1',
                  albumId: 'drv_demo_work',
                  isShared: false,
                  fileName: '季度汇报.pdf',
                  relPath: '工作文档/季度汇报.pdf',
                  logicalPath: `${task.targetDir}/工作文档/季度汇报.pdf`,
                  status: 'missing',
                  expectedSize: 2097152,
                  actualSize: null,
                  suspectedCorrupted: false,
                  defaultAction: 'redownload',
                },
              ]
            : task.taskType === 'note' ||
                task.taskType === 'contact' ||
                task.taskType === 'sms' ||
                task.taskType === 'calllog'
              ? [
                  {
                    itemId: `demo_${task.taskType}_miss_1`,
                    albumId: task.taskType,
                    isShared: false,
                    fileName:
                      task.taskType === 'note'
                        ? 'todos.md'
                        : task.taskType === 'contact'
                          ? 'contacts_latest.vcf'
                          : task.taskType === 'sms'
                            ? 'sms_archive.json'
                            : 'calllog_archive.json',
                    relPath:
                      task.taskType === 'note'
                        ? 'todos/todos.md'
                        : task.taskType === 'contact'
                          ? 'contacts_latest.vcf'
                          : task.taskType === 'sms'
                            ? 'sms_archive.json'
                            : 'calllog_archive.json',
                    logicalPath: `${task.targetDir}/${
                      task.taskType === 'note'
                        ? 'todos/todos.md'
                        : task.taskType === 'contact'
                          ? 'contacts_latest.vcf'
                          : task.taskType === 'sms'
                            ? 'sms_archive.json'
                            : 'calllog_archive.json'
                    }`,
                    status: 'missing',
                    expectedSize: 4096,
                    actualSize: null,
                    suspectedCorrupted: false,
                    defaultAction: 'redownload',
                  },
                ]
              : [
                  {
                    itemId: 'demo_miss_1',
                    albumId: '1',
                    isShared: false,
                    fileName: 'IMG_20261201_101500.jpg',
                    relPath: '相机/IMG_20261201_101500.jpg',
                    logicalPath: `${task.targetDir}/相机/IMG_20261201_101500.jpg`,
                    status: 'missing',
                    expectedSize: 4120000,
                    actualSize: null,
                    suspectedCorrupted: false,
                    defaultAction: 'redownload',
                  },
                  {
                    itemId: 'demo_corrupt_1',
                    albumId: '1',
                    isShared: false,
                    fileName: 'IMG_20261203_184022.jpg',
                    relPath: '相机/IMG_20261203_184022.jpg',
                    logicalPath: `${task.targetDir}/相机/IMG_20261203_184022.jpg`,
                    status: mode === 'deep' ? 'sha1_mismatch' : 'size_mismatch',
                    expectedSize: 5452595,
                    actualSize: 65536,
                    suspectedCorrupted: true,
                    defaultAction: 'overwrite',
                  },
                  {
                    itemId: 'demo_edited_1',
                    albumId: '1',
                    isShared: false,
                    fileName: 'IMG_20261205_091100.jpg',
                    relPath: '相机/IMG_20261205_091100.jpg',
                    logicalPath: `${task.targetDir}/相机/IMG_20261205_091100.jpg`,
                    status: mode === 'deep' ? 'sha1_mismatch' : 'size_mismatch',
                    expectedSize: 3250585,
                    actualSize: 3565158,
                    suspectedCorrupted: false,
                    defaultAction: 'skip',
                  },
                ];
      const missingCount = sampleItems.filter((it) => it.status === 'missing').length;
      const mismatchCount = sampleItems.filter((it) => it.status !== 'missing').length;
      const suspectedCorruptedCount = sampleItems.filter((it) => it.suspectedCorrupted).length;
      const report = {
        taskId: task.id,
        mode,
        status: 'succeeded',
        checkedAt: now,
        totalChecked: task.syncedCount || sampleItems.length,
        okCount: Math.max(0, (task.syncedCount || sampleItems.length) - sampleItems.length),
        missingCount,
        mismatchCount,
        suspectedCorruptedCount,
        unreadableCount: 0,
        prunedDeletedCount: 0,
        truncated: false,
        items: sampleItems,
      };
      this.verifyReports.set(task.id, report);
      const { items: _omit, ...summary } = report;
      void _omit;
      task.lastVerifySummary = summary;
      ctx.runs.unshift({
        runId: ctx.allocateRunId(),
        taskId: task.id,
        accountId: task.accountId,
        taskName: task.name,
        triggerType: 'verify',
        status: 'partial',
        startedAt: now - 3,
        finishedAt: now,
        downloadedCount: 0,
        skippedCount: summary.okCount,
        failedCount: sampleItems.length,
        bytesTransferred: 0,
        message: `${mode === 'deep' ? '深度校验' : '快速校验'}发现 ${sampleItems.length} 项异常：缺失 ${missingCount}，不匹配 ${mismatchCount}（疑似损坏 ${suspectedCorruptedCount}）`,
      });
      if (ctx.runs.length > ctx.runHistoryLimit) {
        ctx.runs.length = ctx.runHistoryLimit;
      }
      return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: 'verify' });
    }

    if (m === 'GET' && p === '/api/tasks/verify-report') {
      const taskId = req.searchParams.get('taskId') || '';
      return jsonResponse({ ok: true, taskId, report: this.verifyReports.get(taskId) ?? null });
    }

    if (m === 'POST' && p === '/api/tasks/repair') {
      const body = req.bodyJson<{ taskId?: string; actions?: Array<{ itemId?: string; action?: string }> }>();
      const task = ctx.tasks.find((t) => t.id === body.taskId);
      if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
      const actions = Array.isArray(body.actions) ? body.actions : [];
      if (actions.length === 0) {
        return errorResponse('请至少勾选一项要补拉或处理的文件', 400, { errorCode: 'REPAIR_NO_ACTIONS' });
      }
      const allForget = actions.every((a) => String(a.action || '') === 'forget');
      if (!allForget) {
        const rConflict = findDemoDirConflict(
          ctx.tasks,
          task.id,
          task.targetDir,
          task.includePrivateAlbum || task.includePrivateNotes ? task.privateEffectivePath : '',
        );
        if (rConflict) {
          return errorResponse(
            `目标目录或私密目录与任务「${rConflict.name}」存在路径重叠，请先调整为独立目录后再补拉`,
            409,
            { errorCode: 'TASK_DIR_CONFLICT' },
          );
        }
      }
      const forgetIds = new Set(
        actions
          .filter((a) => String(a.action || '') === 'forget')
          .map((a) => String(a.itemId || ''))
          .filter(Boolean),
      );
      const actedIds = new Set(actions.map((a) => String(a.itemId || '')).filter(Boolean));
      const repairedCount = Math.max(0, actedIds.size - forgetIds.size);
      const existing = this.verifyReports.get(task.id);
      if (existing && Array.isArray(existing.items)) {
        const prevItems = existing.items as Array<Record<string, unknown>>;
        const removedForgetCount = prevItems.filter((it) => forgetIds.has(String(it.itemId || ''))).length;
        const remaining = prevItems.filter((it) => !actedIds.has(String(it.itemId || '')));
        const missingCount = remaining.filter((it) => it.status === 'missing').length;
        const mismatchCount = remaining.filter(
          (it) => it.status === 'size_mismatch' || it.status === 'sha1_mismatch',
        ).length;
        const suspectedCorruptedCount = remaining.filter((it) => Boolean(it.suspectedCorrupted)).length;
        const unreadableCount = remaining.filter((it) => it.status === 'unreadable').length;
        const totalChecked = Math.max(0, Number(existing.totalChecked || 0) - removedForgetCount);
        const prunedDeletedCount = Number(existing.prunedDeletedCount || 0) + removedForgetCount;
        const updated = {
          ...existing,
          items: remaining,
          totalChecked,
          prunedDeletedCount,
          missingCount,
          mismatchCount,
          suspectedCorruptedCount,
          unreadableCount,
          okCount: Math.max(0, totalChecked - missingCount - mismatchCount - unreadableCount),
        };
        this.verifyReports.set(task.id, updated);
        const { items: _omit2, ...summary } = updated;
        void _omit2;
        task.lastVerifySummary = summary;
      }
      const now = Math.floor(Date.now() / 1000);
      ctx.runs.unshift({
        runId: ctx.allocateRunId(),
        taskId: task.id,
        accountId: task.accountId,
        taskName: task.name,
        triggerType: 'repair',
        status: 'succeeded',
        startedAt: now - 4,
        finishedAt: now,
        downloadedCount: repairedCount,
        skippedCount: forgetIds.size,
        failedCount: 0,
        bytesTransferred: repairedCount * 4 * 1024 * 1024,
        message:
          forgetIds.size > 0
            ? `异常补拉完成：成功 ${repairedCount}，跳过 ${forgetIds.size}，失败 0（已清理失效记录 ${forgetIds.size} 项）`
            : `异常补拉完成：成功 ${repairedCount}，跳过 0，失败 0`,
      });
      if (ctx.runs.length > ctx.runHistoryLimit) {
        ctx.runs.length = ctx.runHistoryLimit;
      }
      return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: 'repair' });
    }

    return null;
  }
}
