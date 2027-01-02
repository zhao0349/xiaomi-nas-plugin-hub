export interface MiCloudFailedRecoveryGuidance {
  reason: string;
  action: string;
}

const FAILED_ITEM_RECOVERY_MAP: Record<string, MiCloudFailedRecoveryGuidance> = {
  BLOCK_DOWNLOAD_FAILED: {
    reason: '分块下载未完成',
    action: '请按上方错误详情排查后重试。',
  },
  BLOCK_HTTP_ERROR: {
    reason: '分块下载返回 HTTP 异常',
    action: '云端链路波动或临时限流可能导致失败，建议稍后点击“重试全部失败项”。',
  },
  BLOCK_SHA1_MISMATCH: {
    reason: '分块内容校验不一致',
    action: '传输过程中可能出现数据损坏，建议点击“重试全部失败项”重新下载。',
  },
  FILE_SHA1_MISMATCH: {
    reason: '完整文件校验不一致',
    action: '下载后的文件与云端摘要不符，建议点击“重试全部失败项”重新拉取。',
  },
  NETWORK_ERROR: {
    reason: '网络连接异常或请求超时',
    action: '请确认 NAS 网络连通后点击“重试全部失败项”。',
  },
  STORAGE_META_FAILED: {
    reason: '读取云端存储元数据失败',
    action: '可能是云端接口临时波动或登录态失效，建议稍后重试或刷新账号状态。',
  },
  DOWNLOAD_FAILED: {
    reason: '文件下载失败',
    action: '建议检查网络与目标磁盘空间后点击“重试全部失败项”。',
  },
  TARGET_NAME_CONFLICT: {
    reason: '目标目录存在同名文件冲突',
    action: '请检查 NAS 目标目录中的同名文件后，再点击“重试全部失败项”。',
  },
  NOTE_NAME_CONFLICT: {
    reason: '云笔记导出文件名冲突',
    action: '请检查目标目录中的同名笔记文件，确认无需保留冲突后重试。',
  },
  TODO_WRITE_FAILED: {
    reason: '待办事项写入 NAS 失败',
    action: '请检查目标目录权限与剩余空间后点击“重试全部失败项”。',
  },
  CONTACT_AVATAR_FAILED: {
    reason: '联系人头像下载或保存失败',
    action: '联系人主体信息不受影响，可稍后点击“重试全部失败项”补拉头像。',
  },
};

const DEFAULT_FAILED_ITEM_RECOVERY: MiCloudFailedRecoveryGuidance = {
  reason: '本次同步处理未成功',
  action: '建议先点击“重试全部失败项”；若持续失败，请结合上方错误详情排查网络、账号状态或目标目录权限。',
};

export function failedItemRecoveryGuidance(errorCode?: string | null): MiCloudFailedRecoveryGuidance {
  const key = (errorCode || '').trim().toUpperCase();
  return FAILED_ITEM_RECOVERY_MAP[key] ?? DEFAULT_FAILED_ITEM_RECOVERY;
}

export function formatFailedItemRecoveryHint(errorCode?: string | null): string {
  const { reason, action } = failedItemRecoveryGuidance(errorCode);
  return `建议操作：${reason}，${action}`;
}

export function runStatusMeta(status: string): { label: string; tone: 'success' | 'primary' | 'warning' | 'danger' | 'neutral' } {
  switch (status) {
    case 'succeeded':
      return { label: '成功', tone: 'success' };
    case 'running':
      return { label: '运行中', tone: 'primary' };
    case 'queued':
      return { label: '排队中', tone: 'primary' };
    case 'partial':
      return { label: '部分失败', tone: 'warning' };
    case 'e2ee_required':
      return { label: '需解锁 E2EE', tone: 'warning' };
    case 'auth_expired':
      return { label: '登录已过期', tone: 'danger' };
    case 'cancelled':
      return { label: '已停止', tone: 'neutral' };
    case 'interrupted':
      return { label: '运行中断', tone: 'warning' };
    case 'failed':
      return { label: '失败', tone: 'danger' };
    default:
      return { label: status || '空闲', tone: 'neutral' };
  }
}

export type MiCloudReadErrorScope = 'state' | 'tasks' | 'accounts';

export interface MiCloudReadErrorState {
  state: string;
  tasks: string;
  accounts: string;
  lastScope: MiCloudReadErrorScope | null;
}

export interface MiCloudActiveReadError {
  scope: MiCloudReadErrorScope;
  message: string;
}

export function createEmptyMiCloudReadErrors(): MiCloudReadErrorState {
  return {
    state: '',
    tasks: '',
    accounts: '',
    lastScope: null,
  };
}

export function applyMiCloudReadFailure(
  prev: MiCloudReadErrorState,
  scope: MiCloudReadErrorScope,
  message: string,
): MiCloudReadErrorState {
  const normalized = message.trim() || '无法读取小米云备份状态';
  return {
    ...prev,
    [scope]: normalized,
    lastScope: scope,
  };
}

export function applyMiCloudReadSuccess(
  prev: MiCloudReadErrorState,
  scope: MiCloudReadErrorScope,
): MiCloudReadErrorState {
  if (scope === 'state') {
    return createEmptyMiCloudReadErrors();
  }
  const next: MiCloudReadErrorState = {
    ...prev,
    [scope]: '',
  };
  if (next.lastScope === scope) {
    next.lastScope = next.state
      ? 'state'
      : next.tasks
        ? 'tasks'
        : next.accounts
          ? 'accounts'
          : null;
  }
  return next;
}

export function getActiveMiCloudReadError(
  errors: MiCloudReadErrorState,
): MiCloudActiveReadError | null {
  if (errors.lastScope) {
    const lastMsg = errors[errors.lastScope].trim();
    if (lastMsg.length > 0) {
      return { scope: errors.lastScope, message: lastMsg };
    }
  }
  for (const scope of ['state', 'tasks', 'accounts'] as const) {
    const msg = errors[scope].trim();
    if (msg.length > 0) {
      return { scope, message: msg };
    }
  }
  return null;
}

export function resolveMiCloudRetryScope(
  activeError: MiCloudActiveReadError | null,
  currentTab: 'tasks' | 'accounts' | 'runs',
  hasState: boolean,
): MiCloudReadErrorScope {
  if (!hasState || !activeError) return 'state';
  if (activeError.scope === 'state') return 'state';
  if (activeError.scope === currentTab) return activeError.scope;
  return 'state';
}
