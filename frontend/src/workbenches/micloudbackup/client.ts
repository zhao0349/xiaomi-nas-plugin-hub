import {
  buildEndpointUrl,
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../lib/workbenchClient';
import { triggerBrowserBlobDownload } from '../../lib/nasDownload';

export class MiCloudApiError extends Error {
  readonly code: string | null;
  readonly status: number;

  constructor(message: string, code: string | null = null, status = 0) {
    super(message);
    this.name = 'MiCloudApiError';
    this.code = code;
    this.status = status;
  }
}

function getContext() {
  const ctx = resolveWorkbenchRuntimeContext('micloudbackup');
  if (!ctx) {
    throw new MiCloudApiError('无法识别插件入口，请从插件市场重新打开小米云备份。');
  }
  return { ...ctx, sessionToken: '', csrfToken: '' };
}

export async function mcbGet<T>(path: string, signal?: AbortSignal): Promise<T> {
  const result = await workbenchApiGet<T>(getContext(), '/api/' + path.replace(/^\/+/, ''), {
    credentials: 'include',
    timeoutMs: 30000,
    signal,
  });
  if (!result.ok || !result.data) {
    throw new MiCloudApiError(result.error || '读取数据失败，请重试。', result.errorCode, result.status);
  }
  return result.data;
}

export async function mcbPost<T>(path: string, body: unknown = {}, signal?: AbortSignal): Promise<T> {
  const result = await workbenchApiPost<T>(getContext(), '/api/' + path.replace(/^\/+/, ''), body, {
    credentials: 'include',
    timeoutMs: 45000,
    signal,
  });
  if (!result.ok || !result.data) {
    throw new MiCloudApiError(result.error || '操作失败，请重试。', result.errorCode, result.status);
  }
  return result.data;
}

export async function mcbDownloadRebuildReport(taskId: string, runId: string, reportPath: string): Promise<void> {
  const ctx = getContext();
  const url = buildEndpointUrl(ctx.basePath,
    `/api/tasks/rebuild-report?taskId=${encodeURIComponent(taskId)}&runId=${encodeURIComponent(runId)}`,
    ctx.assetBase);
  const response = await fetch(url, { credentials: 'include' });
  if (!response.ok || !/^text\/plain(?:;|$)/i.test(response.headers.get('Content-Type') || '')) {
    throw new MiCloudApiError('无法下载本地文件清单，请确认运行记录和清单仍然存在。', null, response.status);
  }
  const filename = reportPath.split('/').pop() || 'rebuild-local-only.txt';
  if (!triggerBrowserBlobDownload(await response.blob(), filename)) {
    throw new MiCloudApiError('当前客户端未能触发下载，请按显示的路径查看清单。');
  }
}
