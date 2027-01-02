import type { IconPathRenderer } from './types';

export type WorkbenchMediaIconName =
  | 'image-layers'
  | 'compose-topology'
  | 'magnet-link'
  | 'speed-gauge'
  | 'qr-code'
  | 'folder-plus'
  | 'play'
  | 'pause'
  | 'terminal-log'
  | 'volume-on'
  | 'volume-off'
  | 'fullscreen'
  | 'fullscreen-exit'
  | 'grid-2x2'
  | 'single-view'
  | 'calendar'
  | 'snapshot'
  | 'stop-square'
  | 'record-dot';

export const WORKBENCH_MEDIA_ICONS: Record<WorkbenchMediaIconName, IconPathRenderer> = {
  'image-layers': (toneOpacity) => (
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

  ),
  'compose-topology': (toneOpacity) => (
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

  ),
  'magnet-link': (toneOpacity) => (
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

  ),
  'speed-gauge': (toneOpacity) => (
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

  ),
  'qr-code': (toneOpacity) => (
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

  ),
  'folder-plus': (toneOpacity) => (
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

  ),
  'play': (toneOpacity) => (
    <polygon
      points="7 5.5 18 12 7 18.5 7 5.5"
      fill="currentColor"
      fillOpacity={toneOpacity}
    />

  ),
  'pause': (toneOpacity) => (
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

  ),
  'terminal-log': (toneOpacity) => (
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

  ),
  'volume-on': (toneOpacity) => (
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

  ),
  'volume-off': (toneOpacity) => (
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

  ),
  'fullscreen': () => (
    <>
      <polyline points="4.5 9 4.5 4.5 9 4.5" />
      <polyline points="15 4.5 19.5 4.5 19.5 9" />
      <polyline points="19.5 15 19.5 19.5 15 19.5" />
      <polyline points="9 19.5 4.5 19.5 4.5 15" />
    </>

  ),
  'fullscreen-exit': () => (
    <>
      <polyline points="9 4.5 9 9 4.5 9" />
      <polyline points="15 4.5 15 9 19.5 9" />
      <polyline points="19.5 15 15 15 15 19.5" />
      <polyline points="4.5 15 9 15 9 19.5" />
    </>

  ),
  'grid-2x2': (toneOpacity) => (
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

  ),
  'single-view': (toneOpacity) => (
    <>
      <rect x="3.5" y="5" width="17" height="14" rx="2.5" fill="currentColor" fillOpacity={toneOpacity} />
      <rect x="3.5" y="5" width="17" height="14" rx="2.5" />
      <circle cx="12" cy="12" r="2.2" />
    </>

  ),
  'calendar': (toneOpacity) => (
    <>
      <rect x="4" y="5.5" width="16" height="14.5" rx="2.5" fill="currentColor" fillOpacity={toneOpacity} />
      <rect x="4" y="5.5" width="16" height="14.5" rx="2.5" />
      <line x1="8.5" y1="3.5" x2="8.5" y2="7" />
      <line x1="15.5" y1="3.5" x2="15.5" y2="7" />
      <line x1="4" y1="10" x2="20" y2="10" />
    </>

  ),
  'snapshot': (toneOpacity) => (
    <>
      <path
        d="M4.5 8a2 2 0 0 1 2-2h2l1.3-1.8h4.4L15.5 6h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-11a2 2 0 0 1-2-2V8Z"
        fill="currentColor"
        fillOpacity={toneOpacity}
      />
      <path d="M4.5 8a2 2 0 0 1 2-2h2l1.3-1.8h4.4L15.5 6h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-11a2 2 0 0 1-2-2V8Z" />
      <circle cx="12" cy="12.5" r="3" />
    </>

  ),
  'stop-square': (toneOpacity) => (
    <>
      <rect x="6" y="6" width="12" height="12" rx="2.5" fill="currentColor" fillOpacity={toneOpacity} />
      <rect x="6" y="6" width="12" height="12" rx="2.5" />
    </>

  ),
  'record-dot': (toneOpacity) => (
    <>
      <circle cx="12" cy="12" r="8" fill="currentColor" fillOpacity={toneOpacity} />
      <circle cx="12" cy="12" r="8" />
      <circle cx="12" cy="12" r="3.5" fill="currentColor" stroke="none" />
    </>

  ),
};
