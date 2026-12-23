export type DemoRouteId =
  | 'market'
  | 'devicemanager'
  | 'dockerctl'
  | 'nvr'
  | 'songloft'
  | 'pcbackup'
  | 'webdav'
  | 'qbittorrent'
  | 'motrix'
  | '115sync'
  | 'aliyundrivesync'
  | 'micloudbackup';

export const DEMO_ROUTE_NAV_ITEMS: ReadonlyArray<{ id: DemoRouteId; label: string }> = [
  { id: 'market', label: '插件市场' },
  { id: 'devicemanager', label: '设备管家' },
  { id: 'dockerctl', label: 'Docker' },
  { id: 'nvr', label: '摄像头录像' },
  { id: 'songloft', label: '小爱点歌台' },
  { id: 'pcbackup', label: 'PC 备份' },
  { id: 'webdav', label: 'WebDAV' },
  { id: 'qbittorrent', label: 'qBittorrent' },
  { id: 'motrix', label: 'Motrix' },
  { id: '115sync', label: '115 云备份' },
  { id: 'aliyundrivesync', label: '阿里云盘备份' },
  { id: 'micloudbackup', label: '小米云备份' },
];

const VALID_ROUTE_SET = new Set<string>(DEMO_ROUTE_NAV_ITEMS.map((item) => item.id));

export function parseHashRoute(hash: string): DemoRouteId {
  const cleaned = hash.replace(/^#\/?/, '').split(/[?#]/)[0].trim();
  return VALID_ROUTE_SET.has(cleaned) ? (cleaned as DemoRouteId) : 'market';
}
