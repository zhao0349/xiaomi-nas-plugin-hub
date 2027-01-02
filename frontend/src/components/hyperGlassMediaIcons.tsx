import React from 'react';
import type { HyperGlassIconName } from './HyperGlassIcon';

export function renderMediaAndOverlayIconPaths(
  name: HyperGlassIconName,
  toneOpacity: string,
): React.ReactNode | null {
  switch (name) {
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

    case 'eye':
      return (
        <>
          <path
            d="M2.5 12s3.5-6 9.5-6 9.5 6 9.5 6-3.5 6-9.5 6-9.5-6-9.5-6z"
            fill="currentColor"
            fillOpacity={toneOpacity}
          />
          <path d="M2.5 12s3.5-6 9.5-6 9.5 6 9.5 6-3.5 6-9.5 6-9.5-6-9.5-6z" />
          <circle cx="12" cy="12" r="2.8" />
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

    default:
      return null;
  }
}
