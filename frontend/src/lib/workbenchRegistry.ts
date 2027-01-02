export type StandaloneWorkbenchPluginId =
  | 'songloft'
  | 'nvr'
  | 'dockerctl'
  | 'pcbackup'
  | 'webdav'
  | 'qbittorrent'
  | 'motrix'
  | '115sync'
  | 'aliyundrivesync'
  | 'micloudbackup';

export const STANDALONE_WORKBENCH_PLUGIN_IDS: readonly StandaloneWorkbenchPluginId[] = [
  'songloft',
  'nvr',
  'dockerctl',
  'pcbackup',
  'webdav',
  'qbittorrent',
  'motrix',
  '115sync',
  'aliyundrivesync',
  'micloudbackup',
] as const;

export function formatBackendUnavailableMessage(actionLabel: string): string {
  return `无法执行「${actionLabel}」：NAS 后端服务当前不可达或尚未就绪，请稍后重试。`;
}

export const EMPTY_NAS_DIRECTORIES: readonly string[] = [] as const;
