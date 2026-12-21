export interface HubAuthSecurityStatus {
  customPasswordConfigured: boolean;
  corrupted: boolean;
  error: string;
}

const DEFAULT_CORRUPTED_MESSAGE = '管理密码记录损坏，请重新设置密码';

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function normalizeHubAuthSecurityStatus(raw: unknown): HubAuthSecurityStatus | null {
  if (!isPlainObject(raw) || raw.ok !== true) {
    return null;
  }
  const corrupted = raw.corrupted === true;
  const errorText =
    typeof raw.error === 'string' && raw.error.trim() ? raw.error.trim() : '';
  return {
    customPasswordConfigured: Boolean(raw.customPasswordConfigured),
    corrupted,
    error: corrupted ? errorText || DEFAULT_CORRUPTED_MESSAGE : '',
  };
}

export function resolveAuthSecurityRecoveryHint(
  entryMode: 'app-embedded' | 'lan-direct',
): string {
  if (entryMode === 'lan-direct') {
    return '当前处于局域网管理面板，请立即点击右侧「立即重置密码」重新设置至少 12 位管理密码以修复损坏记录。';
  }
  return '当前通过小米智能存储原厂免密入口访问，该通道不支持直接重置局域网密码；请打开局域网管理面板重新设置管理密码，或通过 root SSH 检查并恢复管理密码配置文件后点击「重新检测」。';
}
