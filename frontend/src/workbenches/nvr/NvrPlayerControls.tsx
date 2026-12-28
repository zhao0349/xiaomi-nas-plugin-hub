import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type KeyboardEvent,
  type MouseEvent,
  type PointerEvent,
  type ReactNode,
} from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import {
  isTransientModalLayerTop,
  registerTransientModalLayer,
} from '../../components/useModalKeyboardFocus';
import {
  computeRotatedTrackFraction,
  type NvrFullscreenRotation,
} from '../../lib/nvrFullscreenOrientation';

function isFocusVisibleTarget(target: EventTarget | null): boolean {
  const candidate = target as { matches?: (selector: string) => boolean } | null;
  if (!candidate || typeof candidate.matches !== 'function') {
    return false;
  }
  try {
    return candidate.matches(':focus-visible');
  } catch {
    return true;
  }
}

const EDITABLE_SHORTCUT_TARGET_SELECTOR =
  'input, textarea, select, [contenteditable="true"], [contenteditable=""], [contenteditable="plaintext-only"]';
const INTERACTIVE_SHORTCUT_CONTROL_SELECTOR =
  'button:not(.nvr-fs-backdrop), a, [role="slider"], [role="menuitemradio"], .nvr-player-bar, .nvr-speed-menu';

export interface NvrKeyboardEventLike {
  key: string;
  defaultPrevented?: boolean;
  isComposing?: boolean;
  repeat?: boolean;
  altKey?: boolean;
  ctrlKey?: boolean;
  metaKey?: boolean;
  target?: EventTarget | null;
  composedPath?: () => EventTarget[];
}

export type NvrFullscreenShortcutAction =
  | { kind: 'ignore' }
  | { kind: 'consume-repeat' }
  | { kind: 'toggle-play' }
  | { kind: 'seek-delta'; deltaSec: -5 | 5 }
  | { kind: 'toggle-mute' };

export function hasMatchingElementInPath(
  event: Pick<NvrKeyboardEventLike, 'target' | 'composedPath'>,
  selector: string,
): boolean {
  const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
  if (path.length > 0) {
    return path.some((node) => {
      const candidate = node as { matches?: (sel: string) => boolean } | null;
      if (!candidate || typeof candidate.matches !== 'function') {
        return false;
      }
      try {
        return candidate.matches(selector);
      } catch {
        return false;
      }
    });
  }
  const target = event.target as { closest?: (sel: string) => unknown } | null;
  if (!target || typeof target.closest !== 'function') {
    return false;
  }
  try {
    return Boolean(target.closest(selector));
  } catch {
    return false;
  }
}

export function resolveNvrFullscreenWindowShortcut(
  event: NvrKeyboardEventLike,
  options: {
    shown: boolean;
    hasScrubber: boolean;
    muteDisabled: boolean;
  },
): NvrFullscreenShortcutAction {
  if (
    event.defaultPrevented ||
    event.isComposing ||
    event.altKey ||
    event.ctrlKey ||
    event.metaKey
  ) {
    return { kind: 'ignore' };
  }
  if (hasMatchingElementInPath(event, EDITABLE_SHORTCUT_TARGET_SELECTOR)) {
    return { kind: 'ignore' };
  }
  if (options.shown && hasMatchingElementInPath(event, INTERACTIVE_SHORTCUT_CONTROL_SELECTOR)) {
    return { kind: 'ignore' };
  }
  if (event.key === ' ') {
    return event.repeat ? { kind: 'consume-repeat' } : { kind: 'toggle-play' };
  }
  if (event.key === 'ArrowLeft' && options.hasScrubber) {
    return { kind: 'seek-delta', deltaSec: -5 };
  }
  if (event.key === 'ArrowRight' && options.hasScrubber) {
    return { kind: 'seek-delta', deltaSec: 5 };
  }
  if ((event.key === 'm' || event.key === 'M') && !options.muteDisabled) {
    return event.repeat ? { kind: 'consume-repeat' } : { kind: 'toggle-mute' };
  }
  return { kind: 'ignore' };
}

const AUTO_HIDE_MS = 3000;
const SPEED_HOVER_CLOSE_MS = 180;
const SPEED_HOVER_CLICK_GUARD_MS = 350;

export const NVR_PLAYBACK_RATES = [0.5, 1, 2, 4] as const;

export function formatMediaClock(rawSeconds: number): string {
  const total = Number.isFinite(rawSeconds) && rawSeconds > 0 ? Math.floor(rawSeconds) : 0;
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const mm = String(m).padStart(2, '0');
  const ss = String(s).padStart(2, '0');
  return h > 0 ? `${String(h).padStart(2, '0')}:${mm}:${ss}` : `${mm}:${ss}`;
}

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

interface NvrSpeedMenuProps {
  rate: number;
  rates: readonly number[];
  disabled?: boolean;
  testIdPrefix?: string;
  onSelectRate: (rate: number) => void;
  onOpenChange?: (open: boolean) => void;
  onInteraction?: () => void;
}

function NvrSpeedMenu({
  rate,
  rates,
  disabled = false,
  testIdPrefix,
  onSelectRate,
  onOpenChange,
  onInteraction,
}: NvrSpeedMenuProps) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const optionRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const closeTimerRef = useRef<number | null>(null);
  const openedByHoverAtRef = useRef<number>(0);
  const menuLayerId = `nvr-speed-menu-${useId()}`;

  const clearCloseTimer = useCallback(() => {
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  useEffect(() => clearCloseTimer, [clearCloseTimer]);

  useEffect(() => {
    if (disabled && open) {
      clearCloseTimer();
      setOpen(false);
    }
  }, [clearCloseTimer, disabled, open]);

  useEffect(() => {
    onOpenChange?.(open);
  }, [onOpenChange, open]);

  useEffect(() => () => {
    onOpenChange?.(false);
  }, [onOpenChange]);

  useEffect(() => {
    if (!open) return undefined;
    const doc = wrapRef.current?.ownerDocument ?? document;
    const targetWin = doc.defaultView ?? window;
    const unregisterLayer = registerTransientModalLayer(menuLayerId);

    const handleOutsidePointerDown = (event: globalThis.PointerEvent) => {
      const wrap = wrapRef.current;
      if (!wrap) return;
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      if (path.length > 0 ? path.includes(wrap) : wrap.contains(event.target as Node)) {
        return;
      }
      clearCloseTimer();
      setOpen(false);
    };

    const handleEscape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape' || !isTransientModalLayerTop(menuLayerId)) return;
      event.preventDefault();
      event.stopPropagation();
      clearCloseTimer();
      setOpen(false);
      triggerRef.current?.focus({ preventScroll: true });
    };

    doc.addEventListener('pointerdown', handleOutsidePointerDown, true);
    targetWin.addEventListener('keydown', handleEscape, true);
    return () => {
      doc.removeEventListener('pointerdown', handleOutsidePointerDown, true);
      targetWin.removeEventListener('keydown', handleEscape, true);
      unregisterLayer();
    };
  }, [clearCloseTimer, menuLayerId, open]);

  const handlePointerEnter = (event: PointerEvent<HTMLDivElement>) => {
    if (event.pointerType !== 'mouse' || disabled) return;
    clearCloseTimer();
    onInteraction?.();
    if (!open) {
      openedByHoverAtRef.current = Date.now();
      setOpen(true);
    }
  };

  const handlePointerLeave = (event: PointerEvent<HTMLDivElement>) => {
    if (event.pointerType !== 'mouse') return;
    clearCloseTimer();
    closeTimerRef.current = window.setTimeout(() => {
      closeTimerRef.current = null;
      // Hover must not dismiss options while a keyboard user is navigating them.
      if (optionRefs.current.some(option => option?.matches(':focus'))) return;
      setOpen(false);
    }, SPEED_HOVER_CLOSE_MS);
  };

  const focusOption = (index: number) => {
    const count = rates.length;
    if (count === 0) return;
    const nextIdx = (index + count) % count;
    optionRefs.current[nextIdx]?.focus({ preventScroll: true });
  };

  const handleTriggerClick = (event: MouseEvent<HTMLButtonElement>) => {
    if (disabled) return;
    clearCloseTimer();
    onInteraction?.();
    if (event.detail === 0) {
      setOpen(true);
      const activeIdx = Math.max(0, rates.findIndex((r) => Math.abs(r - rate) < 0.01));
      window.requestAnimationFrame(() => focusOption(activeIdx));
      return;
    }
    if (open && Date.now() - openedByHoverAtRef.current < SPEED_HOVER_CLICK_GUARD_MS) {
      return;
    }
    setOpen((prev) => !prev);
  };

  const handleTriggerKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (disabled) return;
    if (event.key === 'ArrowUp' || event.key === 'ArrowDown') {
      event.preventDefault();
      event.stopPropagation();
      clearCloseTimer();
      onInteraction?.();
      setOpen(true);
      window.requestAnimationFrame(() => focusOption(event.key === 'ArrowDown' ? 0 : rates.length - 1));
    }
  };

  const handleMenuKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    clearCloseTimer();
    if (event.key === 'Tab') {
      triggerRef.current?.focus({ preventScroll: true });
      setOpen(false);
    } else if (event.key === 'ArrowDown') {
      event.preventDefault();
      event.stopPropagation();
      focusOption(index + 1);
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      event.stopPropagation();
      focusOption(index - 1);
    } else if (event.key === 'Home') {
      event.preventDefault();
      event.stopPropagation();
      focusOption(0);
    } else if (event.key === 'End') {
      event.preventDefault();
      event.stopPropagation();
      focusOption(rates.length - 1);
    }
  };

  const rateLabel = `${rate}×`;
  const isBoosted = Math.abs(rate - 1) >= 0.01;

  return (
    <div
      ref={wrapRef}
      className="nvr-speed-menu-wrap"
      onPointerEnter={handlePointerEnter}
      onPointerLeave={handlePointerLeave}
      onBlur={(event) => {
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
          clearCloseTimer();
          setOpen(false);
        }
      }}
    >
      <button
        ref={triggerRef}
        type="button"
        disabled={disabled}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuLayerId : undefined}
        title="播放倍速"
        aria-label={`倍速 ${rateLabel}，点击或悬浮选择`}
        data-testid={testIdPrefix ? `${testIdPrefix}-trigger` : undefined}
        className={`nvr-player-btn nvr-player-speed-btn hg-tabular-nums${isBoosted ? ' is-boosted' : ''}${open ? ' is-open' : ''}`}
        onClick={handleTriggerClick}
        onKeyDown={handleTriggerKeyDown}
      >
        {rateLabel}
      </button>

      {open ? (
        <div
          role="menu"
          id={menuLayerId}
          aria-label="播放倍速"
          className="nvr-speed-menu"
          onMouseDown={(event) => event.preventDefault()}
        >
          {rates.map((item, idx) => {
            const active = Math.abs(item - rate) < 0.01;
            return (
              <button
                key={item}
                ref={(el) => {
                  optionRefs.current[idx] = el;
                }}
                type="button"
                role="menuitemradio"
                tabIndex={-1}
                aria-checked={active}
                data-testid={testIdPrefix ? `${testIdPrefix}-${item}` : undefined}
                className={`nvr-speed-option hg-tabular-nums${active ? ' is-active' : ''}`}
                onClick={() => {
                  clearCloseTimer();
                  onSelectRate(item);
                  onInteraction?.();
                  setOpen(false);
                  triggerRef.current?.focus({ preventScroll: true });
                }}
                onKeyDown={(event) => handleMenuKeyDown(event, idx)}
              >
                <span>{item}×</span>
                {active ? <HyperGlassIcon name="check" size={14} /> : <span className="nvr-speed-check-spacer" aria-hidden="true" />}
              </button>
            );
          })}
        </div>
      ) : null}
    </div>
  );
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
