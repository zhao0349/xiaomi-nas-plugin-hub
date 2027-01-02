import type { IconPathRenderer } from './types';

export type NavigationIconName =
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
  | 'arrow-left'
  | 'arrow-up'
  | 'check'
  | 'chevron-up'
  | 'chevron-down'
  | 'chevron-right'
  | 'logout'
  | 'settings-gear'
  | 'plus'
  | 'minus'
  | 'more-horizontal'
  | 'menu-lines'
  | 'pin'
  | 'info-circle'
  | 'broom'
  | 'diagnostics'
  | 'copy'
  | 'bell'
  | 'eye-off';

export const NAVIGATION_ICONS: Record<NavigationIconName, IconPathRenderer> = {
  'hub-prism': (toneOpacity) => (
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
  
  ),
  'search': (toneOpacity) => (
    <>
      <circle cx="11" cy="11" r="6.5" fill="currentColor" fillOpacity={toneOpacity} />
      <circle cx="11" cy="11" r="6.5" />
      <line x1="15.8" y1="15.8" x2="20.5" y2="20.5" />
    </>
  
  ),
  'refresh': () => (
    <>
      <path d="M20 11a8 8 0 0 0-14.3-4.8L4 8" />
      <polyline points="4 3.5 4 8 8.5 8" />
      <path d="M4 13a8 8 0 0 0 14.3 4.8L20 16" />
      <polyline points="20 20.5 20 16 15.5 16" />
    </>
  
  ),
  'download-install': (toneOpacity) => (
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
  
  ),
  'upgrade-arrow': (toneOpacity) => (
    <>
      <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
      <circle cx="12" cy="12" r="8.5" />
      <path d="M12 16V8" />
      <polyline points="8.5 11.5 12 8 15.5 11.5" />
    </>
  
  ),
  'rollback': () => (
    <>
      <path d="M4.5 9.5H14a5.5 5.5 0 1 1 0 11H8" />
      <polyline points="8 6 4.5 9.5 8 13" />
    </>
  
  ),
  'trash-uninstall': (toneOpacity) => (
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
  
  ),
  'open-external': (toneOpacity) => (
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
  
  ),
  'external-lock': (toneOpacity) => (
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
  
  ),
  'coexistence-rings': (toneOpacity) => (
    <>
      <circle cx="9.2" cy="12" r="5.5" fill="currentColor" fillOpacity={toneOpacity} />
      <circle cx="9.2" cy="12" r="5.5" />
      <circle cx="14.8" cy="12" r="5.5" />
    </>
  
  ),
  'theme-auto': (toneOpacity) => (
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
  
  ),
  'theme-sun': (toneOpacity) => (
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
  
  ),
  'theme-moon': (toneOpacity) => (
    <>
      <path
        d="M20.2 14.5A8.2 8.2 0 0 1 9.5 3.8a8.2 8.2 0 1 0 10.7 10.7z"
        fill="currentColor"
        fillOpacity={toneOpacity}
      />
      <path d="M20.2 14.5A8.2 8.2 0 0 1 9.5 3.8a8.2 8.2 0 1 0 10.7 10.7z" />
    </>
  
  ),
  'close': () => (
    <>
      <line x1="6.5" y1="6.5" x2="17.5" y2="17.5" />
      <line x1="17.5" y1="6.5" x2="6.5" y2="17.5" />
    </>
  
  ),
  'check-circle': (toneOpacity) => (
    <>
      <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
      <circle cx="12" cy="12" r="8.5" />
      <polyline points="8.5 12.2 11 14.8 15.8 9.5" />
    </>
  
  ),
  'alert-triangle': (toneOpacity) => (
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
  
  ),
  'shield-check': (toneOpacity) => (
    <>
      <path
        d="M12 3L4.5 6.2v5.3c0 5 3.2 8.8 7.5 10 4.3-1.2 7.5-5 7.5-10V6.2L12 3z"
        fill="currentColor"
        fillOpacity={toneOpacity}
      />
      <path d="M12 3L4.5 6.2v5.3c0 5 3.2 8.8 7.5 10 4.3-1.2 7.5-5 7.5-10V6.2L12 3z" />
      <polyline points="8.8 12.2 11.2 14.5 15.5 9.8" />
    </>
  
  ),
  'spinner': () => (
    <>
      <circle cx="12" cy="12" r="8.5" strokeOpacity="0.25" />
      <path d="M20.5 12a8.5 8.5 0 0 0-8.5-8.5" />
    </>
  
  ),
  'arrow-left': () => (
    <>
      <line x1="19" y1="12" x2="5" y2="12" />
      <polyline points="11 18 5 12 11 6" />
    </>
  
  ),
  'arrow-up': () => (
    <>
      <line x1="12" y1="19" x2="12" y2="5" />
      <polyline points="6 11 12 5 18 11" />
    </>
  
  ),
  'check': () => (
    <polyline points="5 12.5 10 17.5 19 7" />
  ),
  'chevron-up': () => (
    <polyline points="6.5 14.5 12 9 17.5 14.5" />
  ),
  'chevron-down': () => (
    <polyline points="6.5 9.5 12 15 17.5 9.5" />
  ),
  'chevron-right': () => (
    <polyline points="9 6 15 12 9 18" />
  ),
  'logout': () => (
    <>
      <path d="M9.5 20H5.5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h4" />
      <polyline points="15 16.5 19.5 12 15 7.5" />
      <line x1="19.5" y1="12" x2="9" y2="12" />
    </>
  
  ),
  'settings-gear': (toneOpacity) => (
    <>
      <circle cx="8.5" cy="12" r="4" fill="currentColor" fillOpacity={toneOpacity} />
      <circle cx="8.5" cy="12" r="4" />
      <line x1="12.5" y1="12" x2="20.5" y2="12" />
      <line x1="17" y1="12" x2="17" y2="15" />
      <line x1="20" y1="12" x2="20" y2="14.5" />
    </>
  
  ),
  'plus': () => (
    <>
      <line x1="12" y1="5.5" x2="12" y2="18.5" />
      <line x1="5.5" y1="12" x2="18.5" y2="12" />
    </>
  
  ),
  'minus': () => (
    <line x1="5.5" y1="12" x2="18.5" y2="12" />
  ),
  'more-horizontal': () => (
    <>
      <circle cx="5.5" cy="12" r="1.5" fill="currentColor" stroke="none" />
      <circle cx="12" cy="12" r="1.5" fill="currentColor" stroke="none" />
      <circle cx="18.5" cy="12" r="1.5" fill="currentColor" stroke="none" />
    </>
  
  ),
  'menu-lines': () => (
    <>
      <line x1="4.5" y1="6.5" x2="19.5" y2="6.5" />
      <line x1="4.5" y1="12" x2="19.5" y2="12" />
      <line x1="4.5" y1="17.5" x2="19.5" y2="17.5" />
    </>
  
  ),
  'pin': (toneOpacity) => (
    <>
      <path
        d="M9 4.5h6l1 5.5 2.5 2.5v1.5H13v5.5l-1 1-1-1V14H5.5v-1.5L8 10l1-5.5Z"
        fill="currentColor"
        fillOpacity={toneOpacity}
      />
      <path d="M9 4.5h6l1 5.5 2.5 2.5v1.5H5.5v-1.5L8 10l1-5.5Z" />
      <line x1="12" y1="14" x2="12" y2="20" />
    </>
  
  ),
  'info-circle': (toneOpacity) => (
    <>
      <circle cx="12" cy="12" r="8.5" fill="currentColor" fillOpacity={toneOpacity} />
      <circle cx="12" cy="12" r="8.5" />
      <line x1="12" y1="11" x2="12" y2="16" />
      <circle cx="12" cy="8" r="0.75" fill="currentColor" stroke="none" />
    </>
  
  ),
  'broom': (toneOpacity) => (
    <>
      <path
        d="M15.5 3.5l5 5-3.2 3.2-5-5 3.2-3.2Z"
        fill="currentColor"
        fillOpacity={toneOpacity}
      />
      <line x1="18" y1="6" x2="10.5" y2="13.5" />
      <path d="M10.5 13.5L5.5 16l-2 4.5 4.5-2 2.5-5Z" />
    </>
  
  ),
  'diagnostics': (toneOpacity) => (
    <>
      <path
        d="M7 3.5h7l4 4v13a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1v-16a1 1 0 0 1 1-1Z"
        fill="currentColor"
        fillOpacity={toneOpacity}
      />
      <path d="M7 3.5h7l4 4v13a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1v-16a1 1 0 0 1 1-1Z" />
      <polyline points="8.5 14 10.5 14 11.8 11.5 13.2 16 14.5 14 15.8 14" />
    </>
  
  ),
  'copy': (toneOpacity) => (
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
  
  ),
  'bell': (toneOpacity) => (
    <>
      <path
        d="M6 10a6 6 0 1 1 12 0c0 4.2 1.6 6 2.5 7H3.5C4.4 16 6 14.2 6 10Z"
        fill="currentColor"
        fillOpacity={toneOpacity}
      />
      <path d="M6 10a6 6 0 1 1 12 0c0 4.2 1.6 6 2.5 7H3.5C4.4 16 6 14.2 6 10Z" />
      <path d="M9.5 17a2.5 2.5 0 0 0 5 0" />
    </>
  
  ),
  'eye-off': (toneOpacity) => (
    <>
      <path
        d="M3 12s3.5-6 9-6c1.5 0 2.9.4 4.1 1.1M21 12s-3.5 6-9 6c-1.5 0-2.9-.4-4.1-1.1"
        fill="none"
      />
      <circle cx="12" cy="12" r="2.8" fill="currentColor" fillOpacity={toneOpacity} />
      <line x1="4" y1="4" x2="20" y2="20" />
    </>
  
  ),
};
