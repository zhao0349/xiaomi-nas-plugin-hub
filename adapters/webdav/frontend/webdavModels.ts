import type { AdaptivePickerOption } from '../../../frontend/src/lib/pickerState';

export type WebdavDirection = 'upload' | 'download';
export type WebdavSchedule = 'manual' | '15m' | '1h' | '6h' | '24h';
export type WebdavProvider = 'webdav' | 'openlist' | 'onedrive' | 'drive' | 'pikpak' | 'huaweidrive';

export interface WebdavConnection {
  id: string;
  provider?: WebdavProvider;
  name: string;
  url: string;
  username: string;
  hasPassword?: boolean;
  directories: string[];
}

export interface RawBackendWebdavConnection {
  provider?: WebdavProvider;
  id: string;
  name: string;
  url: string;
  username?: string;
  hasPassword?: boolean;
}

export interface SavedWebdavTask {
  id: string;
  name: string;
  direction: WebdavDirection;
  connectionId: string;
  nasPath: string;
  remotePath: string;
  scheduleLabel: string;
  routeSummaryText: string;
  status?: string;
  lastRunText?: string;
}

export const PROVIDERS: Record<WebdavProvider, string> = {
  webdav: 'WebDAV',
  openlist: 'OpenList',
  onedrive: 'OneDrive',
  drive: 'Google Drive',
  pikpak: 'PikPak',
  huaweidrive: '华为云空间',
};

export const PROVIDER_OPTIONS: readonly AdaptivePickerOption<WebdavProvider>[] = (
  Object.keys(PROVIDERS) as WebdavProvider[]
).map((value): AdaptivePickerOption<WebdavProvider> => ({ value, label: PROVIDERS[value] }));

export const WEBDAV_SCHEDULE_OPTIONS: readonly AdaptivePickerOption<WebdavSchedule>[] = [
  { value: 'manual', label: '仅手动' },
  { value: '15m', label: '每 15 分钟' },
  { value: '1h', label: '每 1 小时' },
  { value: '6h', label: '每 6 小时' },
  { value: '24h', label: '每 24 小时' },
] as const;

export interface WebdavTaskFormState {
  name: string;
  direction: WebdavDirection;
  connectionId: string;
  nasPath: string;
  remotePath: string;
  remotePlaceholder: string;
  schedule: WebdavSchedule;
}

export interface WebdavRouteSummary {
  directionLabel: string;
  source: string;
  destination: string;
  isComplete: boolean;
}

export interface WebdavEditPasswordPolicy {
  originChanged: boolean;
  usernameChanged: boolean;
  requiresPasswordReentry: boolean;
  canKeepExistingPassword: boolean;
  hintText: string;
}

export function usesDav(provider?: WebdavProvider): boolean {
  return !provider || provider === 'webdav' || provider === 'openlist';
}

export function readConnection(connection: RawBackendWebdavConnection): WebdavConnection {
  return {
    id: String(connection.id),
    name: String(connection.name),
    provider: connection.provider ?? 'webdav',
    url: String(connection.url ?? ''),
    username: String(connection.username ?? ''),
    hasPassword: Boolean(connection.hasPassword),
    directories: ['/'],
  };
}

export function sameDirectoryEndpoint(
  left: WebdavConnection | null,
  right: WebdavConnection | null,
): boolean {
  return left?.id === right?.id && left?.url === right?.url && left?.username === right?.username;
}

export function formatWebdavConnectionMeta(conn: Pick<WebdavConnection, 'url' | 'username'>): {
  url: string;
  username: string;
  showSeparator: boolean;
} {
  const url = conn.url.trim();
  const username = conn.username.trim();
  return { url, username, showSeparator: Boolean(url && username) };
}

export function createInitialWebdavTaskForm(
  connections: readonly WebdavConnection[] = [],
): WebdavTaskFormState {
  const firstConn = connections[0];
  return {
    name: '',
    direction: 'upload',
    connectionId: firstConn ? firstConn.id : '',
    nasPath: '',
    remotePath: '',
    remotePlaceholder: firstConn ? `请选择${firstConn.name}中的目录` : '请选择远程目录',
    schedule: '6h',
  };
}

export function setWebdavDirection(
  state: WebdavTaskFormState,
  direction: WebdavDirection,
): WebdavTaskFormState {
  if (state.direction === direction) {
    return state;
  }
  return {
    ...state,
    direction,
  };
}

export function setWebdavConnection(
  state: WebdavTaskFormState,
  connectionId: string,
  connections: readonly WebdavConnection[],
): WebdavTaskFormState {
  if (state.connectionId === connectionId) {
    return state;
  }
  const targetConn = connections.find((item) => item.id === connectionId);
  const connName = targetConn ? targetConn.name : '远程连接';
  return {
    ...state,
    connectionId,
    remotePath: '',
    remotePlaceholder: `请选择${connName}中的目录`,
  };
}

export function setWebdavDirectoryPath(
  state: WebdavTaskFormState,
  target: 'nas' | 'remote',
  selectedPath: string,
): WebdavTaskFormState {
  if (!selectedPath.trim()) {
    return state;
  }
  if (target === 'nas') {
    return {
      ...state,
      nasPath: selectedPath,
    };
  }
  return {
    ...state,
    remotePath: selectedPath,
  };
}

export function computeWebdavRouteSummary(
  state: WebdavTaskFormState,
  connections: readonly WebdavConnection[],
): WebdavRouteSummary {
  const conn = connections.find((item) => item.id === state.connectionId);
  const nasEndpoint = state.nasPath.trim() ? `NAS (${state.nasPath})` : '待选择';
  const remoteEndpoint =
    state.remotePath.trim() && conn ? `${conn.name} (${state.remotePath})` : '待选择';

  if (state.direction === 'upload') {
    return {
      directionLabel: 'NAS → 远程 · 上传',
      source: nasEndpoint,
      destination: remoteEndpoint,
      isComplete: nasEndpoint !== '待选择' && remoteEndpoint !== '待选择',
    };
  }

  return {
    directionLabel: '远程 → NAS · 下载',
    source: remoteEndpoint,
    destination: nasEndpoint,
    isComplete: nasEndpoint !== '待选择' && remoteEndpoint !== '待选择',
  };
}

export function canSaveWebdavTask(state: WebdavTaskFormState): boolean {
  return Boolean(
    state.name.trim() &&
      state.connectionId.trim() &&
      state.nasPath.trim() &&
      state.remotePath.trim(),
  );
}

export function extractWebdavUrlOrigin(rawUrl: string): string | null {
  const trimmed = (rawUrl ?? '').trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    const scheme = parsed.protocol.replace(/:$/, '').toLowerCase();
    if (scheme !== 'http' && scheme !== 'https') {
      return null;
    }
    const host = parsed.hostname.replace(/^\[|\]$/g, '').toLowerCase().replace(/\.+$/, '');
    if (!host) {
      return null;
    }
    let port = scheme === 'https' ? 443 : 80;
    if (parsed.port) {
      const portNum = Number(parsed.port);
      if (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535) {
        return null;
      }
      port = portNum;
    }
    return `${scheme}://${host}:${port}`;
  } catch {
    return null;
  }
}

export function resolveWebdavEditPasswordPolicy(
  original: { url: string; username: string; hasPassword?: boolean } | null,
  draft: { url: string; username: string },
): WebdavEditPasswordPolicy {
  if (!original) {
    return {
      originChanged: false,
      usernameChanged: false,
      requiresPasswordReentry: false,
      canKeepExistingPassword: false,
      hintText: '如需认证请填写访问密码或应用专用口令，匿名节点可留空。',
    };
  }
  const oldOrigin = extractWebdavUrlOrigin(original.url);
  const newOrigin = extractWebdavUrlOrigin(draft.url);
  const originChanged = Boolean(oldOrigin && newOrigin && oldOrigin !== newOrigin);
  const usernameChanged = (original.username ?? '').trim() !== (draft.username ?? '').trim();
  const hadSecret = Boolean(original.hasPassword);
  const newUser = (draft.username ?? '').trim();
  const requiresPasswordReentry = originChanged
    ? Boolean(hadSecret || newUser)
    : usernameChanged
      ? Boolean(hadSecret)
      : false;
  const canKeepExistingPassword = !originChanged && !usernameChanged && hadSecret;

  let hintText = '当前连接未保存密码，如需认证请填写新密码，留空保持无密码。';
  if (requiresPasswordReentry) {
    hintText = '变更服务地址或用户名后须重新输入密码（禁止跨站点或跨账号复用已保存凭据）。';
  } else if (canKeepExistingPassword) {
    hintText = '留空保持当前已保存密码不变，填写则更新密码。';
  } else if (originChanged) {
    hintText = '当前连接未保存密码且未填写用户名，留空将保持无密码连接。';
  }

  return {
    originChanged,
    usernameChanged,
    requiresPasswordReentry,
    canKeepExistingPassword,
    hintText,
  };
}
