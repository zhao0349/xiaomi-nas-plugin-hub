import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type HTMLAttributes, type ReactNode } from 'react';
import {
  isTransientModalLayerTop,
  registerTransientModalLayer,
} from '../../components/useModalKeyboardFocus';
import { acquireModalScrollLock, resolveScrollLockTarget } from '../../lib/modalScrollLock';
import {
  detectTouchMobileDevice,
  isIosGravityInverted,
  isPortraitViewport,
  resolveGravityLandscapeDirection,
  type NvrFullscreenRotation,
  type NvrLandscapeDirection,
} from '../../lib/nvrFullscreenOrientation';
import {
  NvrPlayIcon,
  NvrPlayerControlBar,
  NvrPlayerFullscreenOverlay,
  type NvrPlayerBarConfig,
} from './NvrPlayerControls';

export { NvrPlayIcon };

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';
const GRAVITY_DEBOUNCE_MS = 250;
const useIsomorphicLayoutEffect = typeof window !== 'undefined' ? useLayoutEffect : useEffect;

function isStageNativeFullscreen(el: HTMLDivElement): boolean {
  return el.matches(':fullscreen') || el.ownerDocument.fullscreenElement === el;
}

export function useNvrFullscreen() {
  const [stage, stageRef] = useState<HTMLDivElement | null>(null);
  const [mode, setMode] = useState<'inline' | 'native' | 'window'>('inline');
  const [portrait, setPortrait] = useState<boolean>(false);
  const [fallbackDirection, setFallbackDirection] = useState<NvrLandscapeDirection>('cw');
  const currentDirectionRef = useRef<NvrLandscapeDirection>('cw');
  const pendingDirectionRef = useRef<NvrLandscapeDirection | null>(null);
  const debounceTimerRef = useRef<number | null>(null);
  const layerId = `nvr-fullscreen-${useId()}`;
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const restoreSelectorRef = useRef<string | null>(null);
  const wasFullscreenRef = useRef(false);
  const win = stage?.ownerDocument.defaultView;
  const touch = detectTouchMobileDevice(win);
  const fullscreen = mode !== 'inline';

  const capturePreviousFocus = useCallback((el: HTMLDivElement) => {
    const root = el.getRootNode?.() as (Document | ShadowRoot) | null;
    const doc = el.ownerDocument;
    const active =
      ((root && 'activeElement' in root ? root.activeElement : null) ??
        doc.activeElement) as HTMLElement | null;
    if (active && active !== doc.body && active !== doc.documentElement) {
      previousFocusRef.current = active;
      restoreSelectorRef.current = el.contains(active)
        ? active.matches('[data-nvr-fs-trigger="true"]')
          ? '[data-nvr-fs-trigger="true"]'
          : '.nvr-player-viewport[tabindex="0"]'
        : null;
    } else {
      restoreSelectorRef.current = null;
    }
  }, []);

  const restorePreviousFocus = useCallback(() => {
    const target = previousFocusRef.current;
    const fallbackSelector = restoreSelectorRef.current;
    previousFocusRef.current = null;
    restoreSelectorRef.current = null;
    const focusTarget =
      target && target.isConnected
        ? target
        : stage?.isConnected
          ? stage.querySelector<HTMLElement>(fallbackSelector ?? '[data-nvr-fs-trigger="true"]') ??
            stage.querySelector<HTMLElement>('.nvr-player-viewport[tabindex="0"]')
          : null;
    if (!focusTarget || !focusTarget.isConnected || typeof focusTarget.focus !== 'function') {
      return;
    }
    focusTarget.focus({ preventScroll: true });
    if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(() => {
        if (!focusTarget.isConnected) return;
        const root = focusTarget.getRootNode?.() as (Document | ShadowRoot) | null;
        const active =
          ((root && 'activeElement' in root ? root.activeElement : null) ??
            focusTarget.ownerDocument.activeElement) as Element | null;
        if (
          !active ||
          active === focusTarget.ownerDocument.body ||
          active === focusTarget.ownerDocument.documentElement ||
          (root instanceof ShadowRoot && active === root.host)
        ) {
          focusTarget.focus({ preventScroll: true });
        }
      });
    }
  }, [stage]);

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
    const sync = () => {
      const isNative = isStageNativeFullscreen(stage);
      setMode((prev) => (isNative ? 'native' : prev === 'native' ? 'inline' : prev));
    };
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
        const focusables = Array.from(stage.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter(
          (el) => !el.closest('[inert]') && el.getAttribute('aria-hidden') !== 'true',
        );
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
      if (!active && (!stage || !isStageNativeFullscreen(stage))) orientation.unlock();
    }).catch(() => { /* The portrait layout also works with rotation locked. */ });
    return () => {
      active = false;
      if (locked) orientation.unlock();
    };
  }, [stage, win, touch, mode]);

  useIsomorphicLayoutEffect(() => {
    if (!fullscreen) {
      if (debounceTimerRef.current !== null && win) {
        win.clearTimeout(debounceTimerRef.current);
        debounceTimerRef.current = null;
      }
      pendingDirectionRef.current = null;
      currentDirectionRef.current = 'cw';
      setFallbackDirection('cw');
      setPortrait(false);
      return;
    }
    if (!win || !touch) {
      setPortrait(false);
      return;
    }
    const syncPortrait = () => setPortrait(isPortraitViewport(win));
    syncPortrait();
    const orientation = win.screen?.orientation;
    const portraitMedia = win.matchMedia?.('(orientation: portrait)');
    win.addEventListener('resize', syncPortrait);
    win.addEventListener('orientationchange', syncPortrait);
    orientation?.addEventListener?.('change', syncPortrait);
    portraitMedia?.addEventListener?.('change', syncPortrait);
    return () => {
      win.removeEventListener('resize', syncPortrait);
      win.removeEventListener('orientationchange', syncPortrait);
      orientation?.removeEventListener?.('change', syncPortrait);
      portraitMedia?.removeEventListener?.('change', syncPortrait);
    };
  }, [fullscreen, touch, win]);

  useEffect(() => {
    if (!win || !fullscreen || !touch || !portrait) {
      return;
    }
    // Intentionally passive: do not call DeviceMotionEvent.requestPermission() on iOS 13+
    // to avoid interrupting fullscreen playback with a system motion permission prompt.
    // iOS Safari rotates natively in LAN browser mode; portrait-locked WebViews fall back to cw 90deg.
    // isIosGravityInverted still corrects sign inversion when motion events fire without prompting.
    const isIos = isIosGravityInverted(win.navigator);
    let hasMotionSignal = false;
    const clearPending = () => {
      if (debounceTimerRef.current !== null) {
        win.clearTimeout(debounceTimerRef.current);
        debounceTimerRef.current = null;
      }
      pendingDirectionRef.current = null;
    };
    const scheduleDirection = (next: NvrLandscapeDirection | null) => {
      if (!next || next === currentDirectionRef.current) {
        clearPending();
        return;
      }
      if (pendingDirectionRef.current === next) {
        return;
      }
      clearPending();
      pendingDirectionRef.current = next;
      debounceTimerRef.current = win.setTimeout(() => {
        debounceTimerRef.current = null;
        pendingDirectionRef.current = null;
        currentDirectionRef.current = next;
        setFallbackDirection(next);
      }, GRAVITY_DEBOUNCE_MS);
    };
    const onMotion = (event: DeviceMotionEvent) => {
      const accel = event.accelerationIncludingGravity;
      if (!accel) return;
      if (typeof accel.x === 'number' && Number.isFinite(accel.x) && typeof accel.y === 'number' && Number.isFinite(accel.y)) {
        hasMotionSignal = true;
      }
      scheduleDirection(resolveGravityLandscapeDirection({
        kind: 'motion',
        x: accel.x,
        y: accel.y,
        z: accel.z,
        isIos,
      }));
    };
    const onOrientation = (event: DeviceOrientationEvent) => {
      if (hasMotionSignal) return;
      scheduleDirection(resolveGravityLandscapeDirection({
        kind: 'orientation',
        beta: event.beta,
        gamma: event.gamma,
      }));
    };
    win.addEventListener('devicemotion', onMotion, { passive: true });
    win.addEventListener('deviceorientation', onOrientation, { passive: true });
    return () => {
      clearPending();
      win.removeEventListener('devicemotion', onMotion);
      win.removeEventListener('deviceorientation', onOrientation);
    };
  }, [fullscreen, portrait, touch, win]);

  const rotation: NvrFullscreenRotation = fullscreen && touch && portrait ? fallbackDirection : 'none';

  const exitFullscreen = useCallback(async () => {
    if (!stage) return;
    if (mode === 'window') {
      setMode('inline');
      return;
    }
    if (mode === 'native') {
      const doc = stage.ownerDocument;
      if (isStageNativeFullscreen(stage)) {
        try {
          await doc.exitFullscreen();
        } catch {
          /* The browser may have handled Escape first. */
        }
      }
      if (!isStageNativeFullscreen(stage)) {
        setMode('inline');
      }
    }
  }, [mode, stage]);

  const toggleFullscreen = useCallback(async () => {
    if (!stage) return;
    if (mode !== 'inline') {
      await exitFullscreen();
      return;
    }
    const doc = stage.ownerDocument;
    const targetWin = doc.defaultView;
    capturePreviousFocus(stage);
    if (doc.fullscreenEnabled && stage.requestFullscreen) {
      try {
        await stage.requestFullscreen();
        if (isStageNativeFullscreen(stage)) {
          if (detectTouchMobileDevice(targetWin)) {
            setPortrait(isPortraitViewport(targetWin));
          }
          setMode('native');
          return;
        }
      } catch { /* Embedded browsers may restrict the native API. */ }
    }
    if (detectTouchMobileDevice(targetWin)) {
      setPortrait(isPortraitViewport(targetWin));
    }
    setMode('window');
  }, [capturePreviousFocus, exitFullscreen, mode, stage]);

  return { stageRef, fullscreen, touch, rotation, toggleFullscreen, exitFullscreen };
}

type StageProps = HTMLAttributes<HTMLDivElement> & {
  controls: ReturnType<typeof useNvrFullscreen>;
  paused: boolean;
  showInlinePlay?: boolean;
  bar?: NvrPlayerBarConfig;
  hideFullscreenCenterButton?: boolean;
  children: ReactNode;
};

export function NvrFullscreenStage({
  controls,
  paused,
  showInlinePlay,
  bar,
  hideFullscreenCenterButton,
  children,
  className = '',
  ...inlineProps
}: StageProps) {
  const { stageRef, fullscreen, touch, rotation } = controls;
  const inlineClickable = !fullscreen && Boolean(inlineProps.onClick);
  const { 'data-testid': testId, ...viewportInlineProps } = inlineProps as HTMLAttributes<HTMLDivElement> & {
    'data-testid'?: string;
  };
  return (
    <div
      ref={stageRef}
      data-testid={testId}
      data-nvr-rotate={fullscreen && rotation !== 'none' ? rotation : undefined}
      className={`nvr-player-shell ${className}${fullscreen ? ' is-nvr-fullscreen' : ''}${touch ? ' is-nvr-touch' : ''}`}
    >
      <div className="nvr-fullscreen-frame">
        <div
          {...(!fullscreen ? viewportInlineProps : {})}
          className={`nvr-player-viewport${inlineClickable ? ' is-nvr-clickable' : ''}`}
        >
          {children}
          {!fullscreen && paused && showInlinePlay ? (
            inlineProps.onClick ? (
              <span className="nvr-inline-play" aria-hidden="true">
                <NvrPlayIcon />
              </span>
            ) : (
              <button
                type="button"
                className="nvr-inline-play"
                aria-label="播放"
                onClick={bar?.onTogglePlay}
              >
                <NvrPlayIcon />
              </button>
            )
          ) : null}
        </div>
        {fullscreen && bar ? (
          <NvrPlayerFullscreenOverlay
            rotation={rotation}
            bar={bar}
            hideCenterButton={hideFullscreenCenterButton}
            initialTouch={touch}
          />
        ) : !fullscreen && bar ? (
          <NvrPlayerControlBar
            variant="docked"
            config={bar}
            rotation="none"
          />
        ) : null}
      </div>
    </div>
  );
}
