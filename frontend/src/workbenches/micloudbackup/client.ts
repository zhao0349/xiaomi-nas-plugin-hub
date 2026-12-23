import {
  resolveWorkbenchRuntimeContext,
  workbenchApiGet,
  workbenchApiPost,
} from '../../lib/workbenchClient';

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
