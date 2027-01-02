import React, { createContext, useContext, useEffect, useRef, useState } from 'react';
import { HyperGlassIcon, type HyperGlassIconName } from './HyperGlassIcon';
import { useSlidingThumb } from '../lib/useSlidingThumb';

export type ThemeMode = 'auto' | 'light' | 'dark';
export type ResolvedTheme = 'light' | 'dark';

const THEME_STORAGE_KEY = 'xiaomi_nas_ui_theme';
const THEME_SYNC_EVENT = 'hg-theme-change';

function isThemeMode(val: unknown): val is ThemeMode {
  return val === 'auto' || val === 'light' || val === 'dark';
}

interface ThemeContextValue {
  mode: ThemeMode;
  resolvedTheme: ResolvedTheme;
  setMode: (next: ThemeMode) => void;
}

const ThemeContext = createContext<ThemeContextValue>({
  mode: 'auto',
  resolvedTheme: 'light',
  setMode: () => {},
});

function readInitialMode(): ThemeMode {
  if (typeof window === 'undefined') {
    return 'auto';
  }
  try {
    const saved = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (saved === 'light' || saved === 'dark' || saved === 'auto') {
      return saved;
    }
  } catch {
    // Ignore storage errors in restricted webviews
  }
  return 'auto';
}

function resolveSystemTheme(): ResolvedTheme {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
    return 'light';
  }
  return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
}

function resolveThemeTargetElement(
  themeTarget?: HTMLElement | ShadowRoot | null,
): HTMLElement | null {
  if (!themeTarget) {
    return null;
  }
  if ('host' in themeTarget && themeTarget.host && typeof (themeTarget.host as HTMLElement).setAttribute === 'function') {
    return themeTarget.host as HTMLElement;
  }
  if (typeof (themeTarget as HTMLElement).setAttribute === 'function') {
    return themeTarget as HTMLElement;
  }
  return null;
}

function syncDomTheme(
  mode: ThemeMode,
  resolved: ResolvedTheme,
  themeTarget?: HTMLElement | ShadowRoot | null,
): void {
  if (themeTarget !== undefined && themeTarget !== null) {
    const targetEl = resolveThemeTargetElement(themeTarget);
    if (targetEl) {
      targetEl.setAttribute('data-theme', resolved);
      targetEl.setAttribute('data-theme-mode', mode);
    }
    return;
  }
  if (typeof document === 'undefined') {
    return;
  }
  const root = document.documentElement;
  root.setAttribute('data-theme', resolved);
  root.setAttribute('data-theme-mode', mode);
  const themeColor = resolved === 'dark' ? '#0E1117' : '#F4F6F9';
  let meta = document.querySelector('meta[name="theme-color"]');
  if (!meta && document.head) {
    meta = document.createElement('meta');
    meta.setAttribute('name', 'theme-color');
    document.head.appendChild(meta);
  }
  if (meta) {
    meta.setAttribute('content', themeColor);
  }
}

export const ThemeProvider: React.FC<{
  children: React.ReactNode;
  themeTarget?: HTMLElement | ShadowRoot | null;
}> = ({ children, themeTarget }) => {
  const [mode, setModeState] = useState<ThemeMode>(readInitialMode);
  const [systemTheme, setSystemTheme] = useState<ResolvedTheme>(resolveSystemTheme);

  const resolvedTheme: ResolvedTheme = mode === 'auto' ? systemTheme : mode;
  const lastSelfSyncedRef = useRef<{ mode: ThemeMode; resolved: ResolvedTheme } | null>(null);

  useEffect(() => {
    lastSelfSyncedRef.current = { mode, resolved: resolvedTheme };
    syncDomTheme(mode, resolvedTheme, themeTarget);
    if (themeTarget !== undefined && themeTarget !== null) {
      const targetEl = resolveThemeTargetElement(themeTarget);
      return () => {
        targetEl?.removeAttribute('data-theme');
        targetEl?.removeAttribute('data-theme-mode');
      };
    }
    return undefined;
  }, [mode, resolvedTheme, themeTarget]);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return;
    }
    const mediaQuery = window.matchMedia('(prefers-color-scheme: dark)');
    const handleChange = (event: MediaQueryListEvent) => {
      setSystemTheme(event.matches ? 'dark' : 'light');
    };
    if (typeof mediaQuery.addEventListener === 'function') {
      mediaQuery.addEventListener('change', handleChange);
      return () => mediaQuery.removeEventListener('change', handleChange);
    }
    return undefined;
  }, []);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') {
      return;
    }
    const handleThemeSync = (event: Event) => {
      const detailMode = (event as CustomEvent<{ mode?: unknown }>).detail?.mode;
      if (isThemeMode(detailMode)) {
        setModeState(detailMode);
      }
    };
    const handleStorage = (event: StorageEvent) => {
      if (event.key === THEME_STORAGE_KEY && isThemeMode(event.newValue)) {
        setModeState(event.newValue);
      }
    };
    window.addEventListener(THEME_SYNC_EVENT, handleThemeSync);
    window.addEventListener('storage', handleStorage);
    return () => {
      window.removeEventListener(THEME_SYNC_EVENT, handleThemeSync);
      window.removeEventListener('storage', handleStorage);
    };
  }, []);

  useEffect(() => {
    if (
      (themeTarget !== undefined && themeTarget !== null) ||
      typeof document === 'undefined' ||
      typeof MutationObserver === 'undefined'
    ) {
      return undefined;
    }
    const root = document.documentElement;
    const observer = new MutationObserver(() => {
      const attrTheme = root.getAttribute('data-theme');
      const attrMode = root.getAttribute('data-theme-mode');
      const lastSelf = lastSelfSyncedRef.current;
      if (lastSelf && attrTheme === lastSelf.resolved && attrMode === lastSelf.mode) {
        return;
      }
      if (attrMode === 'auto' && attrTheme === resolveSystemTheme()) {
        if (mode !== 'auto') {
          setModeState('auto');
        }
        return;
      }
      if (
        (attrTheme === 'light' || attrTheme === 'dark') &&
        attrTheme !== resolvedTheme
      ) {
        setModeState(attrTheme);
      } else if (isThemeMode(attrMode) && attrMode !== mode) {
        setModeState(attrMode);
      }
    });
    observer.observe(root, { attributes: true, attributeFilter: ['data-theme', 'data-theme-mode'] });
    return () => observer.disconnect();
  }, [mode, resolvedTheme, themeTarget]);

  const setMode = (next: ThemeMode) => {
    setModeState(next);
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch {
      // Ignore storage quota errors
    }
    const nextResolved = next === 'auto' ? resolveSystemTheme() : next;
    lastSelfSyncedRef.current = { mode: next, resolved: nextResolved };
    syncDomTheme(next, nextResolved, themeTarget);
    if (
      typeof window !== 'undefined' &&
      typeof window.dispatchEvent === 'function' &&
      typeof CustomEvent === 'function'
    ) {
      window.dispatchEvent(new CustomEvent(THEME_SYNC_EVENT, { detail: { mode: next } }));
    }
  };

  return (
    <ThemeContext.Provider value={{ mode, resolvedTheme, setMode }}>
      {children}
    </ThemeContext.Provider>
  );
};

export function useTheme(): ThemeContextValue {
  return useContext(ThemeContext);
}

const THEME_OPTIONS: ReadonlyArray<{
  id: ThemeMode;
  label: string;
  icon: HyperGlassIconName;
}> = [
  { id: 'auto', label: '跟随系统', icon: 'theme-auto' },
  { id: 'light', label: '浅色', icon: 'theme-sun' },
  { id: 'dark', label: '深色', icon: 'theme-moon' },
];

export const ThemeSwitch: React.FC<{ className?: string; menu?: boolean }> = ({ className, menu = false }) => {
  const { mode, setMode } = useTheme();
  const activeIndex = THEME_OPTIONS.findIndex((opt) => opt.id === mode);
  const { containerRef, thumbRef, setItemRef, thumbReady } = useSlidingThumb({
    activeIndex,
    itemCount: THEME_OPTIONS.length,
  });

  const classes = ['hg-theme-switch'];
  if (thumbReady) {
    classes.push('has-sliding-thumb');
  }
  if (className) {
    classes.push(className);
  }

  return (
    <div
      ref={containerRef}
      className={classes.join(' ')}
      role="group"
      aria-label="界面主题模式切换"
    >
      <span ref={thumbRef} className="hg-sliding-thumb hg-theme-thumb" aria-hidden="true" />
      {THEME_OPTIONS.map((opt, idx) => {
        const active = mode === opt.id;
        return (
          <button
            key={opt.id}
            ref={setItemRef(idx)}
            type="button"
            role={menu ? 'menuitemradio' : undefined}
            tabIndex={menu ? -1 : undefined}
            aria-pressed={menu ? undefined : active}
            aria-checked={menu ? active : undefined}
            aria-label={`切换至${opt.label}主题`}
            title={opt.label}
            className={`hg-theme-btn${active ? ' is-active' : ''}`}
            onClick={() => setMode(opt.id)}
          >
            <HyperGlassIcon name={opt.icon} size={15} />
          </button>
        );
      })}
    </div>
  );
};
