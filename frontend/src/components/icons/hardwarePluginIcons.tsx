import type { IconPathRenderer } from './types';

export type HardwarePluginIconName =
  | 'plugin-monitoring'
  | 'plugin-container'
  | 'plugin-backup'
  | 'plugin-download'
  | 'plugin-files'
  | 'plugin-media'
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
  | 'standby-moon';

export const HARDWARE_PLUGIN_ICONS: Record<HardwarePluginIconName, IconPathRenderer> = {
  'plugin-monitoring': (toneOpacity) => (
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
  
  ),
  'plugin-container': (toneOpacity) => (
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
  
  ),
  'plugin-backup': (toneOpacity) => (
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
  
  ),
  'plugin-download': (toneOpacity) => (
    <>
      <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
      <circle cx="12" cy="12" r="8.5" />
      <path d="M12 8v7" />
      <polyline points="9 12.5 12 15.5 15 12.5" />
    </>
  
  ),
  'plugin-files': (toneOpacity) => (
    <>
      <path
        d="M3.5 7.5a2 2 0 0 1 2-2h4.2l2 2.2h6.8a2 2 0 0 1 2 2v7.8a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2V7.5z"
        fill="currentColor"
        fillOpacity={toneOpacity}
      />
      <path d="M3.5 7.5a2 2 0 0 1 2-2h4.2l2 2.2h6.8a2 2 0 0 1 2 2v7.8a2 2 0 0 1-2 2h-13a2 2 0 0 1-2-2V7.5z" />
    </>
  
  ),
  'plugin-media': (toneOpacity) => (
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
  
  ),
  'cpu-chip': (toneOpacity) => (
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
  
  ),
  'memory-dimm': (toneOpacity) => (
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
  
  ),
  'storage-pool': (toneOpacity) => (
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
  
  ),
  'net-duplex': (toneOpacity) => (
    <>
      <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
      <polyline points="7.5 10.5 10 8 12.5 10.5" />
      <line x1="10" y1="8" x2="10" y2="16" />
      <polyline points="11.5 13.5 14 16 16.5 13.5" />
      <line x1="14" y1="16" x2="14" y2="8" />
    </>
  
  ),
  'disk-io': (toneOpacity) => (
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
  
  ),
  'thermometer': (toneOpacity) => (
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
  
  ),
  'cooling-fan': (toneOpacity) => (
    <>
      <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
      <circle cx="12" cy="12" r="2.2" />
      <path d="M12 9.8c0-3 1.5-4.8 3.2-4.5 1.5.3 1.8 2.5-.5 4.8" />
      <path d="M14.2 12c3 0 4.8 1.5 4.5 3.2-.3 1.5-2.5 1.8-4.8-.5" />
      <path d="M12 14.2c0 3-1.5 4.8-3.2 4.5-1.5-.3-1.8-2.5.5-4.8" />
      <path d="M9.8 12c-3 0-4.8-1.5-4.5-3.2.3-1.5 2.5-1.8 4.8.5" />
    </>
  
  ),
  'ups-power': (toneOpacity) => (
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
  
  ),
  'ups-bolt': (toneOpacity) => (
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
  
  ),
  'drive-smart': (toneOpacity) => (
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
  
  ),
  'standby-moon': (toneOpacity) => (
    <>
      <path
        d="M20.2 14.5A8.2 8.2 0 0 1 9.5 3.8a8.2 8.2 0 1 0 10.7 10.7z"
        fill="currentColor"
        fillOpacity={toneOpacity}
      />
      <path d="M20.2 14.5A8.2 8.2 0 0 1 9.5 3.8a8.2 8.2 0 1 0 10.7 10.7z" />
    </>
  
  ),
};
