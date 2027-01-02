import React from 'react';

export type HyperGlassIconName =
  | 'hub-prism'
  | 'search'
  | 'refresh'
  | 'download-install'
  | 'upgrade-arrow'
  | 'rollback'
  | 'trash-uninstall'
  | 'open-external'
  | 'external-lock'
  | 'coexistence-rings'
  | 'theme-auto'
  | 'theme-sun'
  | 'theme-moon'
  | 'close'
  | 'check-circle'
  | 'alert-triangle'
  | 'shield-check'
  | 'spinner'
  | 'plugin-monitoring'
  | 'plugin-container'
  | 'plugin-backup'
  | 'plugin-download'
  | 'plugin-files'
  | 'cpu-chip'
  | 'memory-dimm'
  | 'storage-pool'
  | 'net-duplex'
  | 'disk-io'
  | 'thermometer'
  | 'cooling-fan'
  | 'ups-power'
  | 'ups-bolt'
  | 'drive-smart'
  | 'standby-moon'
  | 'arrow-left'
  | 'arrow-up'
  | 'check'
  | 'docker-box'
  | 'image-layers'
  | 'compose-topology'
  | 'network-virtual'
  | 'volume-disk'
  | 'pc-sync'
  | 'webdav-lock'
  | 'magnet-link'
  | 'torrent-file'
  | 'speed-gauge'
  | 'qr-code'
  | 'folder'
  | 'folder-plus'
  | 'chevron-up'
  | 'chevron-down'
  | 'chevron-right'
  | 'logout'
  | 'settings-gear'
  | 'play'
  | 'pause'
  | 'plus'
  | 'minus'
  | 'terminal-log'
  | 'cloud-key'
  | 'more-horizontal'
  | 'menu-lines'
  | 'pin'
  | 'info-circle'
  | 'broom'
  | 'diagnostics'
  | 'copy'
  | 'plugin-media'
  | 'camera-video'
  | 'volume-on'
  | 'volume-off'
  | 'fullscreen'
  | 'fullscreen-exit'
  | 'grid-2x2'
  | 'single-view'
  | 'calendar'
  | 'snapshot'
  | 'stop-square'
  | 'record-dot'
  | 'bell'
  | 'eye-off';

export interface HyperGlassIconProps {
  name: HyperGlassIconName;
  size?: number;
  className?: string;
}

export const HyperGlassIcon: React.FC<HyperGlassIconProps> = ({
  name,
  size = 18,
  className = '',
}) => {
  const toneOpacity = 'var(--svg-duotone-opacity, 0.16)';

  const renderPaths = () => {
    switch (name) {
      case 'hub-prism':
        return (
          <>
            <polygon
              points="12 2.5 20.5 7.2 20.5 16.8 12 21.5 3.5 16.8 3.5 7.2"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <polygon points="12 2.5 20.5 7.2 20.5 16.8 12 21.5 3.5 16.8 3.5 7.2" />
            <polyline points="3.8 7.4 12 12 20.2 7.4" />
            <line x1="12" y1="12" x2="12" y2="21.3" />
          </>
        );

      case 'search':
        return (
          <>
            <circle cx="11" cy="11" r="6.5" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="11" cy="11" r="6.5" />
            <line x1="15.8" y1="15.8" x2="20.5" y2="20.5" />
          </>
        );

      case 'refresh':
        return (
          <>
            <path d="M20 11a8 8 0 0 0-14.3-4.8L4 8" />
            <polyline points="4 3.5 4 8 8.5 8" />
            <path d="M4 13a8 8 0 0 0 14.3 4.8L20 16" />
            <polyline points="20 20.5 20 16 15.5 16" />
          </>
        );

      case 'download-install':
        return (
          <>
            <rect
              x="4"
              y="14"
              width="16"
              height="6"
              rx="2.5"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M12 3.5v10.5" />
            <polyline points="8 10.5 12 14.5 16 10.5" />
            <path d="M4.5 16.5v1.5a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2v-1.5" />
          </>
        );

      case 'upgrade-arrow':
        return (
          <>
            <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="12" cy="12" r="8.5" />
            <path d="M12 16V8" />
            <polyline points="8.5 11.5 12 8 15.5 11.5" />
          </>
        );

      case 'rollback':
        return (
          <>
            <path d="M4.5 9.5H14a5.5 5.5 0 1 1 0 11H8" />
            <polyline points="8 6 4.5 9.5 8 13" />
          </>
        );

      case 'trash-uninstall':
        return (
          <>
            <path
              d="M6.5 7h11l-.9 11.5a2 2 0 0 1-2 1.8H9.4a2 2 0 0 1-2-1.8L6.5 7z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <line x1="4.5" y1="7" x2="19.5" y2="7" />
            <path d="M9.5 7V5a1.5 1.5 0 0 1 1.5-1.5h2A1.5 1.5 0 0 1 14.5 5v2" />
            <path d="M6.5 7l.9 11.5a2 2 0 0 0 2 1.8h5.2a2 2 0 0 0 2-1.8L17.5 7" />
            <line x1="10" y1="11" x2="10" y2="16.5" />
            <line x1="14" y1="11" x2="14" y2="16.5" />
          </>
        );

      case 'open-external':
        return (
          <>
            <rect
              x="4"
              y="5"
              width="15"
              height="15"
              rx="3"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M13 4h7v7" />
            <line x1="10.5" y1="13.5" x2="20" y2="4" />
            <path d="M19 13.5v4a2.5 2.5 0 0 1-2.5 2.5h-10A2.5 2.5 0 0 1 4 17.5v-10A2.5 2.5 0 0 1 6.5 5h4" />
          </>
        );

      case 'external-lock':
      case 'webdav-lock':
        return (
          <>
            <rect
              x="5"
              y="10.5"
              width="14"
              height="9.5"
              rx="2.5"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="5" y="10.5" width="14" height="9.5" rx="2.5" />
            <path d="M8.5 10.5V7.5a3.5 3.5 0 0 1 7 0v3" />
            <circle cx="12" cy="15.2" r="1.2" />
          </>
        );

      case 'coexistence-rings':
        return (
          <>
            <circle cx="9.2" cy="12" r="5.5" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="9.2" cy="12" r="5.5" />
            <circle cx="14.8" cy="12" r="5.5" />
          </>
        );

      case 'theme-auto':
      case 'pc-sync':
        return (
          <>
            <rect
              x="3.5"
              y="4.5"
              width="17"
              height="11.5"
              rx="2.2"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="3.5" y="4.5" width="17" height="11.5" rx="2.2" />
            <line x1="8.5" y1="19.5" x2="15.5" y2="19.5" />
            <line x1="12" y1="16" x2="12" y2="19.5" />
          </>
        );

      case 'theme-sun':
        return (
          <>
            <circle cx="12" cy="12" r="4.2" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="12" cy="12" r="4.2" />
            <line x1="12" y1="3" x2="12" y2="5.2" />
            <line x1="12" y1="18.8" x2="12" y2="21" />
            <line x1="5.6" y1="5.6" x2="7.2" y2="7.2" />
            <line x1="16.8" y1="16.8" x2="18.4" y2="18.4" />
            <line x1="3" y1="12" x2="5.2" y2="12" />
            <line x1="18.8" y1="12" x2="21" y2="12" />
            <line x1="5.6" y1="18.4" x2="7.2" y2="16.8" />
            <line x1="16.8" y1="7.2" x2="18.4" y2="5.6" />
          </>
        );

      case 'theme-moon':
      case 'standby-moon':
        return (
          <>
            <path
              d="M20.2 14.5A8.2 8.2 0 0 1 9.5 3.8a8.2 8.2 0 1 0 10.7 10.7z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M20.2 14.5A8.2 8.2 0 0 1 9.5 3.8a8.2 8.2 0 1 0 10.7 10.7z" />
          </>
        );

      case 'close':
        return (
          <>
            <line x1="6.5" y1="6.5" x2="17.5" y2="17.5" />
            <line x1="17.5" y1="6.5" x2="6.5" y2="17.5" />
          </>
        );

      case 'check-circle':
        return (
          <>
            <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="12" cy="12" r="8.5" />
            <polyline points="8.5 12.2 11 14.8 15.8 9.5" />
          </>
        );

      case 'alert-triangle':
        return (
          <>
            <path
              d="M10.3 4.2L2.8 17.2a2 2 0 0 0 1.7 3h15a2 2 0 0 0 1.7-3L13.7 4.2a2 2 0 0 0-3.4 0z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M10.3 4.2L2.8 17.2a2 2 0 0 0 1.7 3h15a2 2 0 0 0 1.7-3L13.7 4.2a2 2 0 0 0-3.4 0z" />
            <line x1="12" y1="9.5" x2="12" y2="13.5" />
            <circle cx="12" cy="16.8" r="0.8" fill="currentColor" />
          </>
        );

      case 'shield-check':
        return (
          <>
            <path
              d="M12 3L4.5 6.2v5.3c0 5 3.2 8.8 7.5 10 4.3-1.2 7.5-5 7.5-10V6.2L12 3z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M12 3L4.5 6.2v5.3c0 5 3.2 8.8 7.5 10 4.3-1.2 7.5-5 7.5-10V6.2L12 3z" />
            <polyline points="8.8 12.2 11.2 14.5 15.5 9.8" />
          </>
        );

      case 'spinner':
        return (
          <>
            <circle cx="12" cy="12" r="8.5" strokeOpacity="0.25" />
            <path d="M20.5 12a8.5 8.5 0 0 0-8.5-8.5" />
          </>
        );

      case 'plugin-monitoring':
      case 'cpu-chip':
        return (
          <>
            <rect
              x="6"
              y="6"
              width="12"
              height="12"
              rx="2.5"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="6" y="6" width="12" height="12" rx="2.5" />
            <rect x="9.2" y="9.2" width="5.6" height="5.6" rx="1" />
            <line x1="9" y1="3" x2="9" y2="6" />
            <line x1="15" y1="3" x2="15" y2="6" />
            <line x1="9" y1="18" x2="9" y2="21" />
            <line x1="15" y1="18" x2="15" y2="21" />
            <line x1="3" y1="9" x2="6" y2="9" />
            <line x1="3" y1="15" x2="6" y2="15" />
            <line x1="18" y1="9" x2="21" y2="9" />
            <line x1="18" y1="15" x2="21" y2="15" />
          </>
        );

      case 'memory-dimm':
        return (
          <>
            <rect
              x="3"
              y="7"
              width="18"
              height="9"
              rx="2"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="3" y="7" width="18" height="9" rx="2" />
            <rect x="6.2" y="9.5" width="2.4" height="4" rx="0.5" />
            <rect x="10.8" y="9.5" width="2.4" height="4" rx="0.5" />
            <rect x="15.4" y="9.5" width="2.4" height="4" rx="0.5" />
            <line x1="6" y1="16" x2="6" y2="18.5" />
            <line x1="10" y1="16" x2="10" y2="18.5" />
            <line x1="14" y1="16" x2="14" y2="18.5" />
            <line x1="18" y1="16" x2="18" y2="18.5" />
          </>
        );

      case 'storage-pool':
      case 'volume-disk':
        return (
          <>
            <ellipse
              cx="12"
              cy="6.5"
              rx="7.5"
              ry="3"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <ellipse cx="12" cy="6.5" rx="7.5" ry="3" />
            <path d="M4.5 6.5v5.5c0 1.66 3.36 3 7.5 3s7.5-1.34 7.5-3V6.5" />
            <path d="M4.5 12v5.5c0 1.66 3.36 3 7.5 3s7.5-1.34 7.5-3V12" />
          </>
        );

      case 'net-duplex':
      case 'network-virtual':
        return (
          <>
            <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
            <polyline points="7.5 10.5 10 8 12.5 10.5" />
            <line x1="10" y1="8" x2="10" y2="16" />
            <polyline points="11.5 13.5 14 16 16.5 13.5" />
            <line x1="14" y1="16" x2="14" y2="8" />
          </>
        );

      case 'disk-io':
      case 'drive-smart':
        return (
          <>
            <rect
              x="4"
              y="4"
              width="16"
              height="16"
              rx="3"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="4" y="4" width="16" height="16" rx="3" />
            <circle cx="12" cy="11" r="4" />
            <circle cx="12" cy="11" r="1" fill="currentColor" />
            <line x1="14.5" y1="14.5" x2="17" y2="17" />
            <circle cx="7.5" cy="17" r="0.8" fill="currentColor" />
          </>
        );

      case 'thermometer':
        return (
          <>
            <path
              d="M14 14.76V5.5a2 2 0 1 0-4 0v9.26a4.5 4.5 0 1 0 4 0z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M14 14.76V5.5a2 2 0 1 0-4 0v9.26a4.5 4.5 0 1 0 4 0z" />
            <circle cx="12" cy="17.5" r="1.5" fill="currentColor" />
            <line x1="12" y1="9" x2="12" y2="16" />
          </>
        );

      case 'cooling-fan':
        return (
          <>
            <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="12" cy="12" r="2.2" />
            <path d="M12 9.8c0-3 1.5-4.8 3.2-4.5 1.5.3 1.8 2.5-.5 4.8" />
            <path d="M14.2 12c3 0 4.8 1.5 4.5 3.2-.3 1.5-2.5 1.8-4.8-.5" />
            <path d="M12 14.2c0 3-1.5 4.8-3.2 4.5-1.5-.3-1.8-2.5.5-4.8" />
            <path d="M9.8 12c-3 0-4.8-1.5-4.5-3.2.3-1.5 2.5-1.8 4.8.5" />
          </>
        );

      case 'ups-power':
      case 'ups-bolt':
        return (
          <>
            <rect
              x="5"
              y="4"
              width="14"
              height="16"
              rx="2.5"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="5" y="4" width="14" height="16" rx="2.5" />
            <polyline points="12.8 7.5 9.8 12.2 12.5 12.2 11.2 16.5 14.2 11.8 11.5 11.8 12.8 7.5" />
          </>
        );

      case 'arrow-left':
        return (
          <>
            <line x1="19" y1="12" x2="5" y2="12" />
            <polyline points="11 18 5 12 11 6" />
          </>
        );

      case 'arrow-up':
        return (
          <>
            <line x1="12" y1="19" x2="12" y2="5" />
            <polyline points="6 11 12 5 18 11" />
          </>
        );

      case 'check':
        return <polyline points="5 12.5 10 17.5 19 7" />;

      case 'plugin-container':
      case 'docker-box':
        return (
          <>
            <rect
              x="3.5"
              y="6.5"
              width="17"
              height="11"
              rx="2.5"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="3.5" y="6.5" width="17" height="11" rx="2.5" />
            <line x1="8.5" y1="6.5" x2="8.5" y2="17.5" />
            <line x1="14.5" y1="6.5" x2="14.5" y2="17.5" />
          </>
        );

      case 'image-layers':
        return (
          <>
            <polygon
              points="12 3.5 20.5 8 12 12.5 3.5 8 12 3.5"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <polygon points="12 3.5 20.5 8 12 12.5 3.5 8 12 3.5" />
            <polyline points="3.5 12.5 12 17 20.5 12.5" />
            <polyline points="3.5 16.5 12 21 20.5 16.5" />
          </>
        );

      case 'compose-topology':
        return (
          <>
            <circle cx="6.5" cy="6.5" r="3" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="17.5" cy="6.5" r="3" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="12" cy="17.5" r="3" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="6.5" cy="6.5" r="3" />
            <circle cx="17.5" cy="6.5" r="3" />
            <circle cx="12" cy="17.5" r="3" />
            <line x1="9.5" y1="6.5" x2="14.5" y2="6.5" />
            <line x1="8" y1="9.2" x2="10.6" y2="14.8" />
            <line x1="16" y1="9.2" x2="13.4" y2="14.8" />
          </>
        );

      case 'plugin-backup':
        return (
          <>
            <path
              d="M6.5 18.5h11a4 4 0 0 0 .6-7.9A5.5 5.5 0 0 0 7.4 9a4.5 4.5 0 0 0-.9 9.5z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M6.5 18.5h11a4 4 0 0 0 .6-7.9A5.5 5.5 0 0 0 7.4 9a4.5 4.5 0 0 0-.9 9.5z" />
            <polyline points="10 13.5 12 11.5 14 13.5" />
            <line x1="12" y1="11.5" x2="12" y2="16.5" />
          </>
        );

      case 'plugin-download':
      case 'torrent-file':
        return (
          <>
            <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="12" cy="12" r="8.5" />
            <path d="M12 8v7" />
            <polyline points="9 12.5 12 15.5 15 12.5" />
          </>
        );

      case 'magnet-link':
        return (
          <>
            <path
              d="M6 4.5v6.5a6 6 0 0 0 12 0V4.5"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M6 4.5v6.5a6 6 0 0 0 12 0V4.5" />
            <line x1="4.5" y1="8" x2="8.5" y2="8" />
            <line x1="15.5" y1="8" x2="19.5" y2="8" />
          </>
        );

      case 'speed-gauge':
        return (
          <>
            <path
              d="M4.5 16.5a8.5 8.5 0 1 1 15 0"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M4.5 16.5a8.5 8.5 0 1 1 15 0" />
            <line x1="12" y1="15.5" x2="16" y2="10.5" />
            <circle cx="12" cy="15.5" r="1.5" fill="currentColor" />
          </>
        );

      case 'qr-code':
        return (
          <>
            <rect
              x="4"
              y="4"
              width="6.5"
              height="6.5"
              rx="1.2"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect
              x="13.5"
              y="4"
              width="6.5"
              height="6.5"
              rx="1.2"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect
              x="4"
              y="13.5"
              width="6.5"
              height="6.5"
              rx="1.2"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="4" y="4" width="6.5" height="6.5" rx="1.2" />
            <rect x="13.5" y="4" width="6.5" height="6.5" rx="1.2" />
            <rect x="4" y="13.5" width="6.5" height="6.5" rx="1.2" />
            <path d="M14 14h2.5v2.5H14z" />
            <path d="M17.5 17.5H20V20h-2.5z" />
            <line x1="14" y1="19.5" x2="16" y2="19.5" />
            <line x1="19.5" y1="14" x2="19.5" y2="16" />
          </>
        );

      case 'plugin-files':
      case 'folder':
        return (
          <>
            <path
              d="M3.5 7.5a2 2 0 0 1 2-2h4.2l2 2.2h6.8a2 2 0 0 1 2 2v7.8a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2V7.5z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M3.5 7.5a2 2 0 0 1 2-2h4.2l2 2.2h6.8a2 2 0 0 1 2 2v7.8a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2V7.5z" />
          </>
        );

      case 'folder-plus':
        return (
          <>
            <path
              d="M3.5 7.5a2 2 0 0 1 2-2h4.2l2 2.2h6.8a2 2 0 0 1 2 2v7.8a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2V7.5z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M3.5 7.5a2 2 0 0 1 2-2h4.2l2 2.2h6.8a2 2 0 0 1 2 2v7.8a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2V7.5z" />
            <line x1="12" y1="11" x2="12" y2="16" />
            <line x1="9.5" y1="13.5" x2="14.5" y2="13.5" />
          </>
        );

      case 'chevron-up':
        return <polyline points="6.5 14.5 12 9 17.5 14.5" />;

      case 'chevron-down':
        return <polyline points="6.5 9.5 12 15 17.5 9.5" />;

      case 'logout':
        return (
          <>
            <path d="M9.5 20H5.5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h4" />
            <polyline points="15 16.5 19.5 12 15 7.5" />
            <line x1="19.5" y1="12" x2="9" y2="12" />
          </>
        );

      case 'settings-gear':
      case 'cloud-key':
        return (
          <>
            <circle cx="8.5" cy="12" r="4" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="8.5" cy="12" r="4" />
            <line x1="12.5" y1="12" x2="20.5" y2="12" />
            <line x1="17" y1="12" x2="17" y2="15" />
            <line x1="20" y1="12" x2="20" y2="14.5" />
          </>
        );

      case 'play':
        return (
          <polygon
            points="7 5.5 18 12 7 18.5 7 5.5"
            fill="currentColor"
            fillOpacity={toneOpacity}
          />
        );

      case 'pause':
        return (
          <>
            <rect
              x="6.5"
              y="5.5"
              width="3.8"
              height="13"
              rx="1"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect
              x="13.7"
              y="5.5"
              width="3.8"
              height="13"
              rx="1"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="6.5" y="5.5" width="3.8" height="13" rx="1" />
            <rect x="13.7" y="5.5" width="3.8" height="13" rx="1" />
          </>
        );

      case 'plus':
        return (
          <>
            <line x1="12" y1="5.5" x2="12" y2="18.5" />
            <line x1="5.5" y1="12" x2="18.5" y2="12" />
          </>
        );

      case 'minus':
        return <line x1="5.5" y1="12" x2="18.5" y2="12" />;

      case 'terminal-log':
        return (
          <>
            <rect
              x="3.5"
              y="4.5"
              width="17"
              height="15"
              rx="2.5"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="3.5" y="4.5" width="17" height="15" rx="2.5" />
            <polyline points="7.5 9.5 10.5 12 7.5 14.5" />
            <line x1="12.5" y1="14.5" x2="16.5" y2="14.5" />
          </>
        );

      case 'more-horizontal':
        return (
          <>
            <circle cx="5.5" cy="12" r="1.5" fill="currentColor" stroke="none" />
            <circle cx="12" cy="12" r="1.5" fill="currentColor" stroke="none" />
            <circle cx="18.5" cy="12" r="1.5" fill="currentColor" stroke="none" />
          </>
        );

      case 'menu-lines':
        return (
          <>
            <line x1="4.5" y1="6.5" x2="19.5" y2="6.5" />
            <line x1="4.5" y1="12" x2="19.5" y2="12" />
            <line x1="4.5" y1="17.5" x2="19.5" y2="17.5" />
          </>
        );

      case 'pin':
        return (
          <>
            <path
              d="M9 4.5h6l1 5.5 2.5 2.5v1.5H13v5.5l-1 1-1-1V14H5.5v-1.5L8 10l1-5.5Z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M9 4.5h6l1 5.5 2.5 2.5v1.5H5.5v-1.5L8 10l1-5.5Z" />
            <line x1="12" y1="14" x2="12" y2="20" />
          </>
        );

      case 'info-circle':
        return (
          <>
            <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="12" cy="12" r="8.5" />
            <line x1="12" y1="11" x2="12" y2="16" />
            <circle cx="12" cy="8" r="0.75" fill="currentColor" stroke="none" />
          </>
        );

      case 'broom':
        return (
          <>
            <path
              d="M15.5 3.5l5 5-3.2 3.2-5-5 3.2-3.2Z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <line x1="18" y1="6" x2="10.5" y2="13.5" />
            <path d="M10.5 13.5L5.5 16l-2 4.5 4.5-2 2.5-5Z" />
          </>
        );

      case 'diagnostics':
        return (
          <>
            <path
              d="M7 3.5h7l4 4v13a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1v-16a1 1 0 0 1 1-1Z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M7 3.5h7l4 4v13a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1v-16a1 1 0 0 1 1-1Z" />
            <polyline points="8.5 14 10.5 14 11.8 11.5 13.2 16 14.5 14 15.8 14" />
          </>
        );

      case 'copy':
        return (
          <>
            <rect
              x="9"
              y="9"
              width="10.5"
              height="10.5"
              rx="2"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="9" y="9" width="10.5" height="10.5" rx="2" />
            <path d="M15 9V6.5a2 2 0 0 0-2-2H6.5a2 2 0 0 0-2 2V13a2 2 0 0 0 2 2H9" />
          </>
        );

      case 'chevron-right':
        return <polyline points="9 6 15 12 9 18" />;

      case 'plugin-media':
      case 'camera-video':
        return (
          <>
            <rect
              x="3.5"
              y="6"
              width="12"
              height="12"
              rx="2.5"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <rect x="3.5" y="6" width="12" height="12" rx="2.5" />
            <polygon points="15.5 10 20.5 7 20.5 17 15.5 14" />
          </>
        );

      case 'volume-on':
        return (
          <>
            <polygon
              points="4.5 9.5 8.5 9.5 13.5 5.5 13.5 18.5 8.5 14.5 4.5 14.5"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <polygon points="4.5 9.5 8.5 9.5 13.5 5.5 13.5 18.5 8.5 14.5 4.5 14.5" />
            <path d="M16.5 9a4.5 4.5 0 0 1 0 6" />
            <path d="M19 6.5a8 8 0 0 1 0 11" />
          </>
        );

      case 'volume-off':
        return (
          <>
            <polygon
              points="4.5 9.5 8.5 9.5 13.5 5.5 13.5 18.5 8.5 14.5 4.5 14.5"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <polygon points="4.5 9.5 8.5 9.5 13.5 5.5 13.5 18.5 8.5 14.5 4.5 14.5" />
            <line x1="16.5" y1="9.5" x2="21" y2="14.5" />
            <line x1="21" y1="9.5" x2="16.5" y2="14.5" />
          </>
        );

      case 'fullscreen':
        return (
          <>
            <polyline points="4.5 9 4.5 4.5 9 4.5" />
            <polyline points="15 4.5 19.5 4.5 19.5 9" />
            <polyline points="19.5 15 19.5 19.5 15 19.5" />
            <polyline points="9 19.5 4.5 19.5 4.5 15" />
          </>
        );

      case 'fullscreen-exit':
        return (
          <>
            <polyline points="9 4.5 9 9 4.5 9" />
            <polyline points="15 4.5 15 9 19.5 9" />
            <polyline points="19.5 15 15 15 15 19.5" />
            <polyline points="4.5 15 9 15 9 19.5" />
          </>
        );

      case 'grid-2x2':
        return (
          <>
            <rect x="4" y="4" width="6.5" height="6.5" rx="1.5" fill="currentColor" fillOpacity={toneOpacity} />
            <rect x="13.5" y="4" width="6.5" height="6.5" rx="1.5" fill="currentColor" fillOpacity={toneOpacity} />
            <rect x="4" y="13.5" width="6.5" height="6.5" rx="1.5" fill="currentColor" fillOpacity={toneOpacity} />
            <rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.5" fill="currentColor" fillOpacity={toneOpacity} />
            <rect x="4" y="4" width="6.5" height="6.5" rx="1.5" />
            <rect x="13.5" y="4" width="6.5" height="6.5" rx="1.5" />
            <rect x="4" y="13.5" width="6.5" height="6.5" rx="1.5" />
            <rect x="13.5" y="13.5" width="6.5" height="6.5" rx="1.5" />
          </>
        );

      case 'single-view':
        return (
          <>
            <rect x="3.5" y="5" width="17" height="14" rx="2.5" fill="currentColor" fillOpacity={toneOpacity} />
            <rect x="3.5" y="5" width="17" height="14" rx="2.5" />
            <circle cx="12" cy="12" r="2.2" />
          </>
        );

      case 'calendar':
        return (
          <>
            <rect x="4" y="5.5" width="16" height="14.5" rx="2.5" fill="currentColor" fillOpacity={toneOpacity} />
            <rect x="4" y="5.5" width="16" height="14.5" rx="2.5" />
            <line x1="8.5" y1="3.5" x2="8.5" y2="7" />
            <line x1="15.5" y1="3.5" x2="15.5" y2="7" />
            <line x1="4" y1="10" x2="20" y2="10" />
          </>
        );

      case 'snapshot':
        return (
          <>
            <path
              d="M4.5 8a2 2 0 0 1 2-2h2l1.3-1.8h4.4L15.5 6h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-11a2 2 0 0 1-2-2V8Z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M4.5 8a2 2 0 0 1 2-2h2l1.3-1.8h4.4L15.5 6h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-11a2 2 0 0 1-2-2V8Z" />
            <circle cx="12" cy="12.5" r="3" />
          </>
        );

      case 'stop-square':
        return (
          <>
            <rect x="6" y="6" width="12" height="12" rx="2.5" fill="currentColor" fillOpacity={toneOpacity} />
            <rect x="6" y="6" width="12" height="12" rx="2.5" />
          </>
        );

      case 'record-dot':
        return (
          <>
            <circle cx="12" cy="12" r="8" fill="currentColor" fillOpacity={toneOpacity} />
            <circle cx="12" cy="12" r="8" />
            <circle cx="12" cy="12" r="3.5" fill="currentColor" stroke="none" />
          </>
        );

      case 'bell':
        return (
          <>
            <path
              d="M6 10a6 6 0 1 1 12 0c0 4.2 1.6 6 2.5 7H3.5C4.4 16 6 14.2 6 10Z"
              fill="currentColor"
              fillOpacity={toneOpacity}
            />
            <path d="M6 10a6 6 0 1 1 12 0c0 4.2 1.6 6 2.5 7H3.5C4.4 16 6 14.2 6 10Z" />
            <path d="M9.5 17a2.5 2.5 0 0 0 5 0" />
          </>
        );

      case 'eye-off':
        return (
          <>
            <path
              d="M3 12s3.5-6 9-6c1.5 0 2.9.4 4.1 1.1M21 12s-3.5 6-9 6c-1.5 0-2.9-.4-4.1-1.1"
              fill="none"
            />
            <circle cx="12" cy="12" r="2.8" fill="currentColor" fillOpacity={toneOpacity} />
            <line x1="4" y1="4" x2="20" y2="20" />
          </>
        );
    }
  };

  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.75}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden="true"
    >
      {renderPaths()}
    </svg>
  );
};
