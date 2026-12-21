import { useCallback, useEffect, useRef, useState, type KeyboardEvent, type PointerEvent } from 'react';
import { HyperGlassIcon } from '../../components/HyperGlassIcon';
import {
  computeRotatedTrackFraction,
  type NvrFullscreenRotation,
} from '../../lib/nvrFullscreenOrientation';
import { NvrPlayIcon } from './NvrFullscreenStage';

const AUTO_HIDE_MS = 3000;

function formatMediaClock(rawSeconds: number): string {
  const total = Number.isFinite(rawSeconds) && rawSeconds > 0 ? Math.floor(rawSeconds) : 0;
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const mm = String(m).padStart(2, '0');
  const ss = String(s).padStart(2, '0');
  return h > 0 ? `${String(h).padStart(2, '0')}:${mm}:${ss}` : `${mm}:${ss}`;
}

export interface NvrOriginalFullscreenOverlayProps {
  rotation: NvrFullscreenRotation;
  playing: boolean;
  currentTime: number;
  duration: number;
  muted: boolean;
  rate: number;
  onExitFullscreen: () => void;
  onSeek: (sec: number) => void;
  onTogglePlay: () => void;
  onToggleMute: () => void;
  onCycleRate: () => void;
}

export function NvrOriginalFullscreenOverlay({
  rotation,
  playing,
  currentTime,
  duration,
  muted,
  rate,
  onExitFullscreen,
  onSeek,
  onTogglePlay,
  onToggleMute,
  onCycleRate,
}: NvrOriginalFullscreenOverlayProps) {
  const [controlsVisible, setControlsVisible] = useState(true);
  const [dragging, setDragging] = useState(false);
  const [dragSec, setDragSec] = useState(0);
  const layerRef = useRef<HTMLDivElement | null>(null);
  const backdropRef = useRef<HTMLButtonElement | null>(null);
  const trackRef = useRef<HTMLDivElement | null>(null);
  const hideTimerRef = useRef<number | null>(null);
  const activePointerIdRef = useRef<number | null>(null);

  const safeDuration = Number.isFinite(duration) && duration > 0 ? duration : 0;
  const displayTime = dragging
    ? Math.max(0, Math.min(safeDuration, dragSec))
    : Math.max(0, safeDuration > 0 ? Math.min(safeDuration, currentTime) : currentTime);
  const progressPct = safeDuration > 0 ? Math.max(0, Math.min(100, (displayTime / safeDuration) * 100)) : 0;
  const shown = !playing || controlsVisible || dragging;
  const wasShownRef = useRef(shown);

  const clearHideTimer = useCallback(() => {
    if (hideTimerRef.current !== null) {
      window.clearTimeout(hideTimerRef.current);
      hideTimerRef.current = null;
    }
  }, []);

  const scheduleHide = useCallback(() => {
    clearHideTimer();
    if (!playing || dragging) {
      return;
    }
    hideTimerRef.current = window.setTimeout(() => {
      hideTimerRef.current = null;
      setControlsVisible(false);
    }, AUTO_HIDE_MS);
  }, [clearHideTimer, dragging, playing]);

  useEffect(() => {
    backdropRef.current?.focus({ preventScroll: true });
  }, []);

  useEffect(() => {
    if (wasShownRef.current && !shown) {
      const layer = layerRef.current;
      const backdrop = backdropRef.current;
      if (layer && backdrop) {
        const root = layer.getRootNode?.() as (Document | ShadowRoot) | null;
        const active = (root && 'activeElement' in root ? root.activeElement : null) ??
          layer.ownerDocument.activeElement;
        if (!active || !layer.contains(active)) {
          backdrop.focus({ preventScroll: true });
        }
      }
    }
    wasShownRef.current = shown;
  }, [shown]);

  useEffect(() => {
    if (!playing || dragging) {
      clearHideTimer();
      if (!playing) {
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
  }, [clearHideTimer, controlsVisible, dragging, playing, scheduleHide]);

  const revealAndResetTimer = useCallback(() => {
    setControlsVisible(true);
    scheduleHide();
  }, [scheduleHide]);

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

  const handleBackdropClick = () => {
    if (!playing || dragging) {
      return;
    }
    setControlsVisible((prev) => !prev);
  };

  const handleBackdropKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (event.key === ' ') {
      event.preventDefault();
      onTogglePlay();
      revealAndResetTimer();
    } else if (event.key === 'ArrowLeft') {
      event.preventDefault();
      if (safeDuration > 0) {
        onSeek(Math.max(0, displayTime - 5));
      }
      revealAndResetTimer();
    } else if (event.key === 'ArrowRight') {
      event.preventDefault();
      if (safeDuration > 0) {
        onSeek(Math.min(safeDuration, displayTime + 5));
      }
      revealAndResetTimer();
    }
  };

  const handleTrackPointerDown = (event: PointerEvent<HTMLDivElement>) => {
    event.stopPropagation();
    if (safeDuration <= 0) return;
    if (typeof event.currentTarget.setPointerCapture === 'function') {
      try {
        event.currentTarget.setPointerCapture(event.pointerId);
      } catch {
        // Ignore pointer capture errors on synthetic pointers.
      }
    }
    activePointerIdRef.current = event.pointerId;
    clearHideTimer();
    const target = resolveSeekFromClient(event.clientX, event.clientY);
    setDragging(true);
    setDragSec(target);
    setControlsVisible(true);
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
    if (commit && safeDuration > 0) {
      setDragSec(target);
      onSeek(target);
    }
    setControlsVisible(true);
  };

  const handleTrackKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (safeDuration <= 0) return;
    if (event.key === 'ArrowLeft') {
      event.preventDefault();
      event.stopPropagation();
      onSeek(Math.max(0, displayTime - 5));
      revealAndResetTimer();
    } else if (event.key === 'ArrowRight') {
      event.preventDefault();
      event.stopPropagation();
      onSeek(Math.min(safeDuration, displayTime + 5));
      revealAndResetTimer();
    } else if (event.key === 'Home') {
      event.preventDefault();
      event.stopPropagation();
      onSeek(0);
      revealAndResetTimer();
    } else if (event.key === 'End') {
      event.preventDefault();
      event.stopPropagation();
      onSeek(safeDuration);
      revealAndResetTimer();
    }
  };

  const rateLabel = `${rate}×`;

  return (
    <div ref={layerRef} className={`nvr-orig-fs-layer${shown ? ' is-visible' : ''}`}>
      <button
        ref={backdropRef}
        type="button"
        className="nvr-orig-fs-backdrop"
        aria-label={playing ? (shown ? '隐藏播放控制条' : '显示播放控制条') : '播放控制条已显示'}
        onClick={handleBackdropClick}
        onKeyDown={handleBackdropKeyDown}
      />

      {shown ? (
        <>
          <button
            type="button"
            className={`nvr-orig-fs-center-btn${!playing ? ' is-paused' : ''}`}
            aria-label={playing ? '暂停' : '播放'}
            onClick={(event) => {
              event.stopPropagation();
              onTogglePlay();
              revealAndResetTimer();
            }}
          >
            {playing ? <HyperGlassIcon name="pause" size={44} /> : <NvrPlayIcon />}
          </button>

          <div
            className="nvr-orig-fs-bar"
            onClick={(event) => event.stopPropagation()}
          >
            <div
              ref={trackRef}
              className="nvr-orig-fs-track"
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
              onKeyDown={handleTrackKeyDown}
            >
              <div className="nvr-orig-fs-rail">
                <div className="nvr-orig-fs-fill" style={{ width: `${progressPct}%` }} />
                <span className="nvr-orig-fs-thumb" style={{ left: `${progressPct}%` }} />
              </div>
            </div>

            <div className="nvr-orig-fs-actions">
              <div className="nvr-orig-fs-actions-left">
                <button
                  type="button"
                  className="nvr-orig-fs-btn"
                  aria-label={playing ? '暂停' : '播放'}
                  onClick={() => {
                    onTogglePlay();
                    revealAndResetTimer();
                  }}
                >
                  <HyperGlassIcon name={playing ? 'pause' : 'play'} size={22} />
                </button>
                <span className="nvr-orig-fs-time hg-tabular-nums">
                  {formatMediaClock(displayTime)} / {formatMediaClock(safeDuration)}
                </span>
              </div>

              <div className="nvr-orig-fs-actions-right">
                <button
                  type="button"
                  className="nvr-orig-fs-btn nvr-orig-fs-rate hg-tabular-nums"
                  aria-label={`倍速 ${rateLabel}，点击切换`}
                  onClick={() => {
                    onCycleRate();
                    revealAndResetTimer();
                  }}
                >
                  {rateLabel}
                </button>
                <button
                  type="button"
                  className="nvr-orig-fs-btn"
                  aria-label={muted ? '开启声音' : '静音'}
                  onClick={() => {
                    onToggleMute();
                    revealAndResetTimer();
                  }}
                >
                  <HyperGlassIcon name={muted ? 'volume-off' : 'volume-on'} size={22} />
                </button>
                <button
                  type="button"
                  className="nvr-orig-fs-btn"
                  aria-label="退出全屏"
                  data-testid="nvr-original-fullscreen-exit"
                  onClick={onExitFullscreen}
                >
                  <HyperGlassIcon name="fullscreen-exit" size={24} />
                </button>
              </div>
            </div>
          </div>
        </>
      ) : null}
    </div>
  );
}
