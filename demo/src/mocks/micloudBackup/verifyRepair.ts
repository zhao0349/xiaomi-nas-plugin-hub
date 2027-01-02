import { errorResponse, jsonResponse, type DemoRequestContext } from '../types';
import {
  allocateRunId,
  findDemoTaskDirConflict,
  type MiCloudBackupState,
  type MockTask,
} from './types';

function buildVerifySampleItems(task: MockTask, mode: 'quick' | 'deep') {
  if (task.taskType === 'recorder') {
    return [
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
    ];
  }
  if (task.taskType === 'drive') {
    return [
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
    ];
  }
  if (
    task.taskType === 'note' ||
    task.taskType === 'contact' ||
    task.taskType === 'sms' ||
    task.taskType === 'calllog'
  ) {
    const fileName =
      task.taskType === 'note'
        ? 'todos.md'
        : task.taskType === 'contact'
          ? 'contacts_latest.vcf'
          : task.taskType === 'sms'
            ? 'sms_archive.json'
            : 'calllog_archive.json';
    const relPath = task.taskType === 'note' ? 'todos/todos.md' : fileName;
    return [
      {
        itemId: `demo_${task.taskType}_miss_1`,
        albumId: task.taskType,
        isShared: false,
        fileName,
        relPath,
        logicalPath: `${task.targetDir}/${relPath}`,
        status: 'missing',
        expectedSize: 4096,
        actualSize: null,
        suspectedCorrupted: false,
        defaultAction: 'redownload',
      },
    ];
  }
  return [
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
}

export function handleMiCloudVerifyRepairRoutes(
  state: MiCloudBackupState,
  req: DemoRequestContext,
): Response | null {
  const p = req.path;
  const m = req.method;

  if (m === 'POST' && p === '/api/tasks/verify') {
    const body = req.bodyJson<{ taskId?: string; mode?: string }>();
    const task = state.tasks.find((t) => t.id === body.taskId);
    if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
    const mode = body.mode === 'deep' ? 'deep' : 'quick';
    const now = Math.floor(Date.now() / 1000);
    const sampleItems = buildVerifySampleItems(task, mode);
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
    state.verifyReports.set(task.id, report);
    const { items: _omit, ...summary } = report;
    void _omit;
    task.lastVerifySummary = summary;
    state.runs.unshift({
      runId: allocateRunId(state),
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
    if (state.runs.length > state.runHistoryLimit) {
      state.runs.length = state.runHistoryLimit;
    }
    return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: 'verify' });
  }

  if (m === 'GET' && p === '/api/tasks/verify-report') {
    const taskId = req.searchParams.get('taskId') || '';
    return jsonResponse({ ok: true, taskId, report: state.verifyReports.get(taskId) ?? null });
  }

  if (m === 'POST' && p === '/api/tasks/repair') {
    const body = req.bodyJson<{ taskId?: string; actions?: Array<{ itemId?: string; action?: string }> }>();
    const task = state.tasks.find((t) => t.id === body.taskId);
    if (!task) return errorResponse('任务不存在', 404, { errorCode: 'TASK_NOT_FOUND' });
    const actions = Array.isArray(body.actions) ? body.actions : [];
    if (actions.length === 0) {
      return errorResponse('请至少勾选一项要补拉或处理的文件', 400, { errorCode: 'REPAIR_NO_ACTIONS' });
    }
    const allForget = actions.every((a) => String(a.action || '') === 'forget');
    if (!allForget) {
      const rConflict = findDemoTaskDirConflict(
        state.tasks,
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
    const existing = state.verifyReports.get(task.id);
    if (existing && Array.isArray(existing.items)) {
      const prevItems = existing.items as Array<Record<string, unknown>>;
      const removedForgetCount = prevItems.filter((it) => forgetIds.has(String(it.itemId || ''))).length;
      const remaining = prevItems.filter((it) => !actedIds.has(String(it.itemId || '')));
      const missingCount = remaining.filter((it) => it.status === 'missing').length;
      const mismatchCount = remaining.filter((it) => it.status === 'size_mismatch' || it.status === 'sha1_mismatch').length;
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
      state.verifyReports.set(task.id, updated);
      const { items: _omit2, ...summary } = updated;
      void _omit2;
      task.lastVerifySummary = summary;
    }
    const now = Math.floor(Date.now() / 1000);
    state.runs.unshift({
      runId: allocateRunId(state),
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
    if (state.runs.length > state.runHistoryLimit) {
      state.runs.length = state.runHistoryLimit;
    }
    return jsonResponse({ ok: true, queued: true, taskId: task.id, mode: 'repair' });
  }

  return null;
}
