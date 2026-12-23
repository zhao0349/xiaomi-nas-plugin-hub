import hubIconDataUrl from '../../../hub/web/icon.png';
import iconDevicemanager from '../../../assets/icons/devicemanager.svg';
import iconDockerctl from '../../../assets/icons/dockerctl.svg';
import iconNvr from '../../../assets/icons/nvr.svg';
import iconSongloft from '../../../assets/icons/songloft.svg';
import iconPcbackup from '../../../assets/icons/pcbackup.svg';
import iconWebdav from '../../../assets/icons/webdav.svg';
import icon115sync from '../../../assets/icons/115sync.svg';
import iconAliyun from '../../../assets/icons/aliyundrivesync.svg';
import iconMiCloud from '../../../assets/icons/micloudbackup.svg';
import iconQbittorrent from '../../../adapters/qbittorrent/licenses/qbittorrent-tray.svg';
import iconMotrix from '../../../adapters/motrix/assets/motrix.png';

export const HUB_ICON_DATA_URL: string = hubIconDataUrl;

export const PLUGIN_ICON_DATA_URLS: Record<string, string> = {
  devicemanager: iconDevicemanager,
  dockerctl: iconDockerctl,
  nvr: iconNvr,
  songloft: iconSongloft,
  pcbackup: iconPcbackup,
  webdav: iconWebdav,
  qbittorrent: iconQbittorrent,
  motrix: iconMotrix,
  '115sync': icon115sync,
  aliyundrivesync: iconAliyun,
  micloudbackup: iconMiCloud,
};
