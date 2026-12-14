import { useCallback, useEffect, useId, useRef, useState, type HTMLAttributes, type ReactNode } from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import {
  isTransientModalLayerTop,
  registerTransientModalLayer,
} from '../../components/useModalKeyboardFocus';
import { acquireModalScrollLock, resolveScrollLockTarget } from '../../lib/modalScrollLock';

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function useNvrFullscreen() {
  const [stage, stageRef] = useState<HTMLDivElement | null>(null);
  const [mode, setMode] = useState<'inline' | 'native' | 'window'>('inline');
  const layerId = `nvr-fullscreen-${useId()}`;
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const wasFullscreenRef = useRef(false);
  const win = stage?.ownerDocument.defaultView;
  const touch = !!win && (win.navigator.maxTouchPoints > 0 || win.matchMedia('(any-pointer: coarse)').matches);

  const capturePreviousFocus = useCallback((el: HTMLDivElement) => {
    const root = el.getRootNode?.() as (Document | ShadowRoot) | null;
    const doc = el.ownerDocument;
    const active =
      ((root && 'activeElement' in root ? root.activeElement : null) ??
        doc.activeElement) as HTMLElement | null;
    if (active && active !== doc.body && active !== doc.documentElement) {
      previousFocusRef.current = active;
    }
  }, []);

  const restorePreviousFocus = useCallback(() => {
    const target = previousFocusRef.current;
    previousFocusRef.current = null;
    if (!target || !target.isConnected || typeof target.focus !== 'function') {
      return;
    }
    target.focus({ preventScroll: true });
    if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(() => {
        if (!target.isConnected) return;
        const root = target.getRootNode?.() as (Document | ShadowRoot) | null;
        const active =
          ((root && 'activeElement' in root ? root.activeElement : null) ??
            target.ownerDocument.activeElement) as Element | null;
        if (
          !active ||
          active === target.ownerDocument.body ||
          active === target.ownerDocument.documentElement ||
          (root instanceof ShadowRoot && active === root.host)
        ) {
          target.focus({ preventScroll: true });
        }
      });
    }
  }, []);

  useEffect(() => {
    const isFullscreen = mode !== 'inline';
    if (wasFullscreenRef.current && !isFullscreen) {
      restorePreviousFocus();
    }
    wasFullscreenRef.current = isFullscreen;
  }, [mode, restorePreviousFocus]);

  useEffect(() => {
    if (!stage) return;
    // The Xiaomi desktop shell virtualizes getRootNode(); the stage itself still matches :fullscreen.
    const sync = () => setMode(stage.matches(':fullscreen') ? 'native' : 'inline');
    stage.addEventListener('fullscreenchange', sync);
    return () => stage.removeEventListener('fullscreenchange', sync);
  }, [stage]);

  useEffect(() => {
    if (!stage || mode !== 'window') return;
    // The top layer escapes the clipping and stacking of an embedded workbench without moving its video.
    if (stage.showPopover) {
      stage.setAttribute('popover', 'manual');
      try { stage.showPopover(); }
      catch { stage.removeAttribute('popover'); }
    }
    const releaseScrollLock = acquireModalScrollLock(resolveScrollLockTarget(stage));
    const unregisterLayer = registerTransientModalLayer(layerId);

    const handleKeyDown = (event: KeyboardEvent) => {
      if (!isTransientModalLayerTop(layerId)) {
        return;
      }
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        setMode('inline');
        return;
      }
      if (event.key === 'Tab') {
        const focusables = Array.from(stage.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR));
        if (focusables.length === 0) {
          event.preventDefault();
          stage.focus({ preventScroll: true });
          return;
        }
        const root = stage.getRootNode?.() as (Document | ShadowRoot) | null;
        const active =
          ((root && 'activeElement' in root ? root.activeElement : null) ??
            stage.ownerDocument.activeElement) as HTMLElement | null;
        const currentIndex = active ? focusables.indexOf(active) : -1;
        if (currentIndex === -1) {
          event.preventDefault();
          focusables[event.shiftKey ? focusables.length - 1 : 0].focus({ preventScroll: true });
          return;
        }
        const nextIndex = event.shiftKey
          ? (currentIndex - 1 + focusables.length) % focusables.length
          : (currentIndex + 1) % focusables.length;
        event.preventDefault();
        focusables[nextIndex].focus({ preventScroll: true });
      }
    };

    const targetWin = stage.ownerDocument.defaultView ?? (typeof window !== 'undefined' ? window : null);
    targetWin?.addEventListener('keydown', handleKeyDown, true);
    return () => {
      targetWin?.removeEventListener('keydown', handleKeyDown, true);
      unregisterLayer();
      releaseScrollLock();
      try {
        stage.hidePopover?.();
      } catch {
        /* Ignore if the browser already closed the top-layer popover. */
      }
      stage.removeAttribute('popover');
    };
  }, [layerId, mode, stage]);

  useEffect(() => {
    if (!win || !touch || mode !== 'native') return;
    const orientation = win.screen.orientation as (ScreenOrientation & {
      lock?: (direction: 'landscape') => Promise<void>;
    }) | undefined;
    if (!orientation?.lock) return;
    let active = true;
    let locked = false;
    void orientation.lock('landscape').then(() => {
      locked = true;
      if (!active && !stage?.matches(':fullscreen')) orientation.unlock();
    }).catch(() => { /* The portrait layout also works with rotation locked. */ });
    return () => {
      active = false;
      if (locked) orientation.unlock();
    };
  }, [stage, win, touch, mode]);

  async function toggleFullscreen() {
    if (!stage) return;
    if (mode === 'window') { setMode('inline'); return; }
    const doc = stage.ownerDocument;
    if (mode === 'native') {
      if (stage.matches(':fullscreen')) {
        try { await doc.exitFullscreen(); }
        catch { /* The browser may have handled Escape first. */ }
      }
      return;
    }
    capturePreviousFocus(stage);
    if (doc.fullscreenEnabled && stage.requestFullscreen) {
      try {
        await stage.requestFullscreen();
        if (stage.matches(':fullscreen')) setMode('native');
        return;
      } catch { /* Embedded browsers may restrict the native API. */ }
    }
    setMode('window');
  }
  return { stageRef, fullscreen: mode !== 'inline', touch, toggleFullscreen };
}

type StageProps = HTMLAttributes<HTMLDivElement> & {
  controls: ReturnType<typeof useNvrFullscreen>;
  paused: boolean;
  showInlinePlay?: boolean;
  onTogglePlayback: () => void;
  children: ReactNode;
};

export function NvrPlayIcon() {
  return <HyperGlassIcon name="play" size={64} className="nvr-stage-play-icon" />;
}

export function NvrFullscreenStage({ controls, paused, showInlinePlay, onTogglePlayback, children, className = '',
  ...inlineProps }: StageProps) {
  const { stageRef, fullscreen, toggleFullscreen, touch } = controls;
  const gesture = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (fullscreen) gesture.current?.focus({ preventScroll: true });
  }, [fullscreen]);
  return <div {...inlineProps} {...(fullscreen && {
    onClick: undefined, onKeyDown: undefined, role: undefined, tabIndex: undefined,
    'aria-label': undefined, 'aria-pressed': undefined,
  })} ref={stageRef}
    className={`hg-nvr-stage-box ${className}${fullscreen ? ' is-nvr-fullscreen' : ''}${touch ? ' is-nvr-touch' : ''}`}>
    <div className="nvr-fullscreen-frame">
      {children}
      {fullscreen ? <>
        <button type="button" className="nvr-fullscreen-gesture" aria-label={paused ? '播放' : '暂停'}
          ref={gesture} onClick={onTogglePlayback}>
          {paused && <NvrPlayIcon />}
        </button>
        {paused && <button type="button" className="nvr-fullscreen-exit" aria-label="退出全屏"
          onClick={() => void toggleFullscreen()}>
          <HyperGlassIcon name="fullscreen-exit" size={28} className="nvr-exit-underlay" />
          <HyperGlassIcon name="fullscreen-exit" size={28} />
        </button>}
      </> : paused && showInlinePlay && (
        <button type="button" className="nvr-inline-play" aria-label="播放" onClick={onTogglePlayback}>
          <NvrPlayIcon />
        </button>
      )}
    </div>
  </div>;
}
