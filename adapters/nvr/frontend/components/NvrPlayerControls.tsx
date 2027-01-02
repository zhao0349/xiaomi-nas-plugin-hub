import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type MouseEvent,
  type PointerEvent,
  type ReactNode,
} from 'react';
import { HyperGlassIcon } from '../../../../frontend/src/components/HyperGlassIcon';
import {
  computeRotatedTrackFraction,
  type NvrFullscreenRotation,
} from '../lib/nvrFullscreenOrientation';

import {
  AUTO_HIDE_MS,
  NVR_PLAYBACK_RATES,
  formatMediaClock,
  isFocusVisibleTarget,
  resolveNvrFullscreenWindowShortcut,
} from './nvrPlayerShortcuts';
import { NvrSpeedMenu } from './NvrSpeedMenu';

export {
  NVR_PLAYBACK_RATES,
  formatMediaClock,
  hasMatchingElementInPath,
  resolveNvrFullscreenWindowShortcut,
  type NvrFullscreenShortcutAction,
  type NvrKeyboardEventLike,
} from './nvrPlayerShortcuts';

export function NvrPlayIcon({ size = 30 }: { size?: number } = {}) {
  return <HyperGlassIcon name="play" size={size} className="nvr-stage-play-icon" />;
}


export interface NvrPlayerScrubberProps {
  currentTime: number;
  duration: number;
  onSeek: (sec: number) => void;
}

export interface NvrPlayerBarConfig {
  playing: boolean;
  canPlay: boolean;
  onTogglePlay: () => void;
  playTestId?: string;
  playLabel?: string;
  leftSlot?: ReactNode;
  scrubber?: NvrPlayerScrubberProps;
  snapshot?: {
    busy: boolean;
    disabled: boolean;
    onClick: () => void;
    testId?: string;
  };
  speed?: {
    rate: number;
    rates?: readonly number[];
    disabled?: boolean;
    testIdPrefix?: string;
    onSelectRate: (rate: number) => void;
  };
  mute: {
    muted: boolean;
    disabled?: boolean;
    label?: string;
    onToggleMute: () => void;
    testId?: string;
  };
  fullscreen: {
    active: boolean;
    onToggle: () => void;
    testId?: string;
  };
}


export interface NvrPlayerControlBarProps {
  variant: 'docked' | 'fullscreen';
  visible?: boolean;
  config: NvrPlayerBarConfig;
  rotation: NvrFullscreenRotation;
  onInteraction?: () => void;
  onHoldVisibilityChange?: (held: boolean) => void;
}

export function NvrPlayerControlBar({
  variant,
  visible = true,
  config,
  rotation,
  onInteraction,
  onHoldVisibilityChange,
}: NvrPlayerControlBarProps) {
  const [dragging, setDragging] = useState(false);
  const [dragSec, setDragSec] = useState(0);
  const [hoveringBar, setHoveringBar] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const [focusWithin, setFocusWithin] = useState(false);
  const trackRef = useRef<HTMLDivElement | null>(null);
  const activePointerIdRef = useRef<number | null>(null);

  const scrubber = config.scrubber;
  const safeDuration =
    scrubber && Number.isFinite(scrubber.duration) && scrubber.duration > 0 ? scrubber.duration : 0;
  const currentTime = scrubber ? scrubber.currentTime : 0;
  const displayTime = dragging
    ? Math.max(0, Math.min(safeDuration, dragSec))
    : Math.max(0, safeDuration > 0 ? Math.min(safeDuration, currentTime) : currentTime);
  const progressPct =
    safeDuration > 0 ? Math.max(0, Math.min(100, (displayTime / safeDuration) * 100)) : 0;

  useEffect(() => {
    if (!visible) {
      setHoveringBar(false);
      setFocusWithin(false);
    }
  }, [visible]);

  useEffect(() => {
    onHoldVisibilityChange?.(dragging || hoveringBar || menuOpen || focusWithin);
  }, [dragging, focusWithin, hoveringBar, menuOpen, onHoldVisibilityChange]);

  useEffect(() => () => {
    onHoldVisibilityChange?.(false);
  }, [onHoldVisibilityChange]);

  const resolveSeekFromClient = (clientX: number, clientY: number): number => {
    const track = trackRef.current;
    if (!track || safeDuration <= 0) {
      return 0;
    }
    const fraction = computeRotatedTrackFraction({
      clientX,
      clientY,
      rect: track.getBoundingClientRect(),
      rotation,
    });
    return fraction * safeDuration;
  };

  const handleTrackPointerDown = (event: PointerEvent<HTMLDivElement>) => {
    event.stopPropagation();
    if (!scrubber || safeDuration <= 0) return;
    if (typeof event.currentTarget.setPointerCapture === 'function') {
      try {
        event.currentTarget.setPointerCapture(event.pointerId);
      } catch {
        // Ignore pointer capture errors on synthetic pointers.
      }
    }
    activePointerIdRef.current = event.pointerId;
    const target = resolveSeekFromClient(event.clientX, event.clientY);
    setDragging(true);
    setDragSec(target);
    onInteraction?.();
  };

  const handleTrackPointerMove = (event: PointerEvent<HTMLDivElement>) => {
    if (!dragging || activePointerIdRef.current !== event.pointerId) return;
    event.stopPropagation();
    setDragSec(resolveSeekFromClient(event.clientX, event.clientY));
  };

  const finishTrackDrag = (event: PointerEvent<HTMLDivElement>, commit: boolean) => {
    if (activePointerIdRef.current !== event.pointerId) return;
    event.stopPropagation();
    if (typeof event.currentTarget.releasePointerCapture === 'function') {
      try {
        event.currentTarget.releasePointerCapture(event.pointerId);
      } catch {
        // Ignore if capture was already released.
      }
    }
    activePointerIdRef.current = null;
    const target = resolveSeekFromClient(event.clientX, event.clientY);
    setDragging(false);
    if (commit && scrubber && safeDuration > 0) {
      setDragSec(target);
      scrubber.onSeek(target);
    }
    onInteraction?.();
  };

  const handleTrackKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (!scrubber || safeDuration <= 0) return;
    if (event.key === 'ArrowLeft') {
      event.preventDefault();
      event.stopPropagation();
      scrubber.onSeek(Math.max(0, displayTime - 5));
      onInteraction?.();
    } else if (event.key === 'ArrowRight') {
      event.preventDefault();
      event.stopPropagation();
      scrubber.onSeek(Math.min(safeDuration, displayTime + 5));
      onInteraction?.();
    } else if (event.key === 'Home') {
      event.preventDefault();
      event.stopPropagation();
      scrubber.onSeek(0);
      onInteraction?.();
    } else if (event.key === 'End') {
      event.preventDefault();
      event.stopPropagation();
      scrubber.onSeek(safeDuration);
      onInteraction?.();
    }
  };

  const playLabel = config.playLabel ?? (config.playing ? '暂停' : '播放');
  const muteDisabled = Boolean(config.mute.disabled);
  const muteLabel = config.mute.label ?? (muteDisabled ? '无音轨' : config.mute.muted ? '开启声音' : '静音');
  const fsLabel = config.fullscreen.active ? '退出全屏' : '全屏';

  return (
    <div
      className={`nvr-player-bar is-${variant}${variant === 'fullscreen' ? (visible ? ' is-shown' : ' is-hidden') : ''}${scrubber ? ' has-scrubber' : ''}`}
      inert={!visible}
      aria-hidden={!visible || undefined}
      onClick={(event) => {
        if (!visible) return;
        event.stopPropagation();
        onInteraction?.();
      }}
      onKeyDown={(event) => {
        if (!visible) return;
        event.stopPropagation();
      }}
      onPointerDown={(event) => {
        if (!visible) return;
        if (event.pointerType === 'mouse' || event.pointerType === 'touch') {
          setFocusWithin(false);
        }
      }}
      onFocus={(event) => {
        if (!visible) return;
        const visibleFocus = isFocusVisibleTarget(event.target);
        setFocusWithin(visibleFocus);
        if (visibleFocus) {
          onInteraction?.();
        }
      }}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
          setFocusWithin(false);
        }
      }}
      onPointerEnter={(event) => {
        if (!visible) return;
        if (event.pointerType === 'mouse') {
          setHoveringBar(true);
          onInteraction?.();
        }
      }}
      onPointerLeave={(event) => {
        if (event.pointerType === 'mouse') {
          setHoveringBar(false);
        }
      }}
    >
      {variant === 'fullscreen' ? (
        <div className="nvr-player-bar-backdrop" aria-hidden="true">
          <div className="nvr-player-bar-blur-layers">
            <div className="nvr-player-bar-blur-layer" />
            <div className="nvr-player-bar-blur-layer" />
            <div className="nvr-player-bar-blur-layer" />
            <div className="nvr-player-bar-blur-layer" />
            <div className="nvr-player-bar-blur-layer" />
          </div>
          <div className="nvr-player-bar-scrim" />
        </div>
      ) : null}
      {scrubber ? (
        <div
          ref={trackRef}
          className="nvr-player-track"
          role="slider"
          tabIndex={safeDuration > 0 ? 0 : -1}
          aria-label="播放进度"
          aria-valuemin={0}
          aria-valuemax={Math.floor(safeDuration)}
          aria-valuenow={Math.floor(displayTime)}
          aria-valuetext={`${formatMediaClock(displayTime)} / ${formatMediaClock(safeDuration)}`}
          aria-disabled={safeDuration <= 0}
          onPointerDown={handleTrackPointerDown}
          onPointerMove={handleTrackPointerMove}
          onPointerUp={(event) => finishTrackDrag(event, true)}
          onPointerCancel={(event) => finishTrackDrag(event, false)}
          onLostPointerCapture={(event) => finishTrackDrag(event, false)}
          onKeyDown={handleTrackKeyDown}
        >
          <div className="nvr-player-rail">
            <div className="nvr-player-fill" style={{ width: `${progressPct}%` }} />
            <span className="nvr-player-thumb" style={{ left: `${progressPct}%` }} />
          </div>
        </div>
      ) : null}

      <div className="nvr-player-actions">
        <div className="nvr-player-actions-left">
          <button
            type="button"
            className="nvr-player-btn nvr-player-play-btn"
            disabled={!config.canPlay}
            aria-label={playLabel}
            title={playLabel}
            data-testid={config.playTestId}
            onClick={() => {
              config.onTogglePlay();
              onInteraction?.();
            }}
          >
            <HyperGlassIcon name={config.playing ? 'pause' : 'play'} size={20} />
          </button>

          {scrubber ? (
            <span className="nvr-player-time hg-tabular-nums">
              {formatMediaClock(displayTime)} / {formatMediaClock(safeDuration)}
            </span>
          ) : (
            config.leftSlot ?? null
          )}
        </div>

        <div className="nvr-player-actions-right">
          {config.snapshot ? (
            <button
              type="button"
              className="nvr-player-btn"
              disabled={config.snapshot.disabled}
              aria-label={config.snapshot.busy ? '抓拍中…' : '抓拍'}
              title={config.snapshot.busy ? '抓拍中…' : '抓拍'}
              data-testid={config.snapshot.testId}
              onClick={() => {
                config.snapshot!.onClick();
                onInteraction?.();
              }}
            >
              <HyperGlassIcon
                name={config.snapshot.busy ? 'spinner' : 'snapshot'}
                size={19}
                className={config.snapshot.busy ? 'hg-spin' : undefined}
              />
            </button>
          ) : null}

          {config.speed ? (
            <NvrSpeedMenu
              rate={config.speed.rate}
              rates={config.speed.rates ?? NVR_PLAYBACK_RATES}
              disabled={Boolean(config.speed.disabled) || !visible}
              testIdPrefix={config.speed.testIdPrefix}
              onSelectRate={config.speed.onSelectRate}
              onOpenChange={setMenuOpen}
              onInteraction={onInteraction}
            />
          ) : null}

          <button
            type="button"
            className="nvr-player-btn"
            disabled={muteDisabled}
            aria-pressed={!muteDisabled && config.mute.muted}
            aria-label={muteLabel}
            title={muteLabel}
            data-testid={config.mute.testId}
            onClick={() => {
              config.mute.onToggleMute();
              onInteraction?.();
            }}
          >
            <HyperGlassIcon
              name={muteDisabled || config.mute.muted ? 'volume-off' : 'volume-on'}
              size={20}
            />
          </button>

          <button
            type="button"
            className="nvr-player-btn"
            aria-pressed={config.fullscreen.active}
            aria-label={fsLabel}
            title={fsLabel}
            data-nvr-fs-trigger="true"
            data-testid={config.fullscreen.testId}
            onClick={(event) => {
              event.stopPropagation();
              config.fullscreen.onToggle();
            }}
          >
            <HyperGlassIcon
              name={config.fullscreen.active ? 'fullscreen-exit' : 'fullscreen'}
              size={20}
            />
          </button>
        </div>
      </div>
    </div>
  );
}

export interface NvrPlayerFullscreenOverlayProps {
  rotation: NvrFullscreenRotation;
  bar: NvrPlayerBarConfig;
  hideCenterButton?: boolean;
  initialTouch?: boolean;
}

export function NvrPlayerFullscreenOverlay({
  rotation,
  bar,
  hideCenterButton = false,
  initialTouch = false,
}: NvrPlayerFullscreenOverlayProps) {
  const [controlsVisible, setControlsVisible] = useState(true);
  const [barHeld, setBarHeld] = useState(false);
  const [touchMode, setTouchMode] = useState(initialTouch);
  const layerRef = useRef<HTMLDivElement | null>(null);
  const backdropRef = useRef<HTMLButtonElement | null>(null);
  const hideTimerRef = useRef<number | null>(null);
  const lastPointerTypeRef = useRef<string | null>(null);
  const lastPointerPosRef = useRef<{ x: number; y: number } | null>(null);

  const pinned = !bar.playing || barHeld;
  const shown = pinned || controlsVisible;
  const wasShownRef = useRef(shown);

  const clearHideTimer = useCallback(() => {
    if (hideTimerRef.current !== null) {
      window.clearTimeout(hideTimerRef.current);
      hideTimerRef.current = null;
    }
  }, []);

  const scheduleHide = useCallback(() => {
    clearHideTimer();
    if (!bar.playing || barHeld) {
      return;
    }
    hideTimerRef.current = window.setTimeout(() => {
      hideTimerRef.current = null;
      setControlsVisible(false);
    }, AUTO_HIDE_MS);
  }, [bar.playing, barHeld, clearHideTimer]);

  const revealAndResetTimer = useCallback(() => {
    setControlsVisible(true);
    scheduleHide();
  }, [scheduleHide]);

  const latestShortcutStateRef = useRef({ bar, shown, revealAndResetTimer });
  latestShortcutStateRef.current = { bar, shown, revealAndResetTimer };

  useEffect(() => {
    backdropRef.current?.focus({ preventScroll: true });
  }, []);

  useEffect(() => {
    if (wasShownRef.current && !shown) {
      const layer = layerRef.current;
      const backdrop = backdropRef.current;
      if (layer && backdrop) {
        const root = layer.getRootNode?.() as (Document | ShadowRoot) | null;
        const active =
          ((root && 'activeElement' in root ? root.activeElement : null) ??
            layer.ownerDocument.activeElement) as Element | null;
        if (active !== backdrop) {
          backdrop.focus({ preventScroll: true });
        }
      }
    }
    wasShownRef.current = shown;
  }, [shown]);

  useEffect(() => {
    const layer = layerRef.current;
    const targetWin = layer?.ownerDocument.defaultView ?? (typeof window !== 'undefined' ? window : null);
    if (!targetWin) return undefined;
    const handleWindowKeyDown = (event: globalThis.KeyboardEvent) => {
      const { bar: currentBar, shown: isShown, revealAndResetTimer: reveal } = latestShortcutStateRef.current;
      const dur =
        currentBar.scrubber &&
        Number.isFinite(currentBar.scrubber.duration) &&
        currentBar.scrubber.duration > 0
          ? currentBar.scrubber.duration
          : 0;
      const action = resolveNvrFullscreenWindowShortcut(event, {
        shown: isShown,
        hasScrubber: dur > 0,
        muteDisabled: Boolean(currentBar.mute.disabled),
      });
      switch (action.kind) {
        case 'ignore':
          return;
        case 'consume-repeat':
          event.preventDefault();
          return;
        case 'toggle-play':
          event.preventDefault();
          if (currentBar.canPlay) {
            currentBar.onTogglePlay();
          }
          reveal();
          return;
        case 'seek-delta':
          event.preventDefault();
          if (currentBar.scrubber && dur > 0) {
            const next = Math.max(0, Math.min(dur, currentBar.scrubber.currentTime + action.deltaSec));
            currentBar.scrubber.onSeek(next);
          }
          reveal();
          return;
        case 'toggle-mute':
          event.preventDefault();
          currentBar.mute.onToggleMute();
          reveal();
          return;
      }
    };
    targetWin.addEventListener('keydown', handleWindowKeyDown);
    return () => targetWin.removeEventListener('keydown', handleWindowKeyDown);
  }, []);

  useEffect(() => {
    if (!bar.playing || barHeld) {
      clearHideTimer();
      if (!bar.playing) {
        setControlsVisible(true);
      }
      return undefined;
    }
    if (controlsVisible) {
      scheduleHide();
    } else {
      clearHideTimer();
    }
    return clearHideTimer;
  }, [bar.playing, barHeld, clearHideTimer, controlsVisible, scheduleHide]);

  const handleOverlayPointerMove = (event: PointerEvent<HTMLDivElement>) => {
    if (event.pointerType !== 'mouse') return;
    const prev = lastPointerPosRef.current;
    if (prev && prev.x === event.clientX && prev.y === event.clientY) {
      return;
    }
    lastPointerPosRef.current = { x: event.clientX, y: event.clientY };
    setTouchMode(false);
    revealAndResetTimer();
  };

  const handleBackdropPointerDown = (event: PointerEvent<HTMLButtonElement>) => {
    lastPointerTypeRef.current = event.pointerType;
    setTouchMode(event.pointerType !== 'mouse');
  };

  const handleBackdropClick = (event: MouseEvent<HTMLButtonElement>) => {
    const isDesktopOrKeyboard = event.detail === 0 || lastPointerTypeRef.current === 'mouse';
    if (isDesktopOrKeyboard) {
      if (bar.canPlay) {
        bar.onTogglePlay();
      }
      revealAndResetTimer();
      return;
    }
    if (!bar.playing) {
      setControlsVisible(true);
      return;
    }
    setControlsVisible((prev) => !prev);
  };

  const handleBackdropKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (
      event.defaultPrevented ||
      event.nativeEvent?.isComposing ||
      event.altKey ||
      event.ctrlKey ||
      event.metaKey
    ) {
      return;
    }
    if (event.key === ' ' || event.key === 'Enter') {
      event.preventDefault();
      event.stopPropagation();
      if (event.repeat) {
        return;
      }
      if (bar.canPlay) {
        bar.onTogglePlay();
      }
      revealAndResetTimer();
    } else if ((event.key === 'ArrowLeft' || event.key === 'ArrowRight') && bar.scrubber) {
      const dur = Number.isFinite(bar.scrubber.duration) && bar.scrubber.duration > 0 ? bar.scrubber.duration : 0;
      if (dur <= 0) {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      const delta = event.key === 'ArrowLeft' ? -5 : 5;
      bar.scrubber.onSeek(Math.max(0, Math.min(dur, bar.scrubber.currentTime + delta)));
      revealAndResetTimer();
    } else if ((event.key === 'm' || event.key === 'M') && !bar.mute.disabled) {
      event.preventDefault();
      event.stopPropagation();
      if (event.repeat) {
        return;
      }
      bar.mute.onToggleMute();
      revealAndResetTimer();
    }
  };

  const playLabel = bar.playLabel ?? (bar.playing ? '暂停' : '播放');
  const backdropLabel = touchMode
    ? bar.playing
      ? shown
        ? '隐藏播放控制条'
        : '显示播放控制条'
      : '播放控制条已显示'
    : bar.canPlay
      ? playLabel
      : '播放控制条';

  return (
    <div
      ref={layerRef}
      className={`nvr-fs-overlay${shown ? ' is-visible' : ''}`}
      onPointerMove={handleOverlayPointerMove}
    >
      <button
        ref={backdropRef}
        type="button"
        className="nvr-fs-backdrop"
        aria-label={backdropLabel}
        onPointerDown={handleBackdropPointerDown}
        onClick={handleBackdropClick}
        onKeyDown={handleBackdropKeyDown}
      />

      {!hideCenterButton && bar.canPlay && !bar.playing ? (
        <button
          type="button"
          className="nvr-fs-center-btn is-paused"
          aria-label={playLabel}
          onClick={(event) => {
            event.stopPropagation();
            bar.onTogglePlay();
            revealAndResetTimer();
          }}
        >
          <NvrPlayIcon size={34} />
        </button>
      ) : null}

      {!hideCenterButton && bar.canPlay && bar.playing && touchMode ? (
        <button
          type="button"
          className={`nvr-fs-center-btn is-playing-toggle${shown ? ' is-shown' : ' is-hidden'}`}
          inert={!shown}
          aria-hidden={!shown || undefined}
          tabIndex={shown ? 0 : -1}
          aria-label={playLabel}
          onClick={(event) => {
            if (!shown) return;
            event.stopPropagation();
            bar.onTogglePlay();
            revealAndResetTimer();
          }}
        >
          <HyperGlassIcon name="pause" size={34} />
        </button>
      ) : null}

      <NvrPlayerControlBar
        variant="fullscreen"
        visible={shown}
        config={bar}
        rotation={rotation}
        onInteraction={revealAndResetTimer}
        onHoldVisibilityChange={setBarHeld}
      />
    </div>
  );
}
