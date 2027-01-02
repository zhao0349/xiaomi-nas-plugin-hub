import React, { useEffect, useRef, useState } from 'react';
import { HyperGlassIcon, type HyperGlassIconName } from './HyperGlassIcon';
import type { ToastTone } from '../lib/notificationCenter';

export type { ToastTone };

export interface ToastBannerProps {
  id?: string;
  message: string | null;
  toastKey: number;
  tone?: ToastTone;
  onDismiss: () => void;
  onHoverChange?: (hovered: boolean) => void;
  onFocusChange?: (focused: boolean) => void;
}

const EXIT_DURATION_MS = 200;

const TONE_ICON_MAP: Record<ToastTone, HyperGlassIconName> = {
  info: 'info-circle',
  success: 'check-circle',
  warn: 'alert-triangle',
  error: 'alert-triangle',
};

export const ToastBanner: React.FC<ToastBannerProps> = ({
  id,
  message,
  toastKey,
  tone = 'info',
  onDismiss,
  onHoverChange,
  onFocusChange,
}) => {
  const [exiting, setExiting] = useState<{ text: string; tone: ToastTone } | null>(null);
  const lastToastRef = useRef<{ text: string; tone: ToastTone } | null>(null);
  const exitTimerRef = useRef<number | null>(null);
  const toastElRef = useRef<HTMLDivElement | null>(null);
  const swipeTimerRef = useRef<number | null>(null);
  const suppressClickRef = useRef(false);
  const swipeRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    active: boolean;
  } | null>(null);

  useEffect(() => {
    if (exitTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(exitTimerRef.current);
      exitTimerRef.current = null;
    }

    if (message) {
      lastToastRef.current = { text: message, tone };
      setExiting(null);
      return;
    }

    const departing = lastToastRef.current;
    lastToastRef.current = null;
    if (!departing) {
      setExiting(null);
      return;
    }

    const reduceMotion =
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (reduceMotion || typeof window === 'undefined') {
      setExiting(null);
      return;
    }

    setExiting(departing);
    exitTimerRef.current = window.setTimeout(() => {
      exitTimerRef.current = null;
      setExiting(null);
    }, EXIT_DURATION_MS);
  }, [message, toastKey, tone]);

  useEffect(
    () => () => {
      if (exitTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(exitTimerRef.current);
      }
      if (swipeTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(swipeTimerRef.current);
      }
      onHoverChange?.(false);
      onFocusChange?.(false);
    },
    [onFocusChange, onHoverChange],
  );

  const clearSwipeStyles = () => {
    if (swipeTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(swipeTimerRef.current);
      swipeTimerRef.current = null;
    }
    const el = toastElRef.current;
    if (el) {
      el.style.transform = '';
      el.style.opacity = '';
      el.style.transition = '';
    }
  };

  const handleToastPointerDown = (event: React.PointerEvent<HTMLDivElement>) => {
    if (!isEntering || event.button !== 0) {
      return;
    }
    if ((event.target as Element | null)?.closest('.hg-toast-dismiss-btn')) {
      return;
    }
    const reduceMotion =
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (reduceMotion) {
      return;
    }
    clearSwipeStyles();
    suppressClickRef.current = false;
    swipeRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      active: false,
    };
    try {
      event.currentTarget.setPointerCapture(event.pointerId);
    } catch {
      /* Ignore synthetic pointer events */
    }
  };

  const handleToastPointerMove = (event: React.PointerEvent<HTMLDivElement>) => {
    const swipe = swipeRef.current;
    if (!swipe || swipe.pointerId !== event.pointerId) {
      return;
    }
    const dx = event.clientX - swipe.startX;
    const dy = Math.max(0, event.clientY - swipe.startY);
    if (!swipe.active && Math.hypot(dx, dy) <= 6) {
      return;
    }
    swipe.active = true;
    suppressClickRef.current = true;
    const el = toastElRef.current;
    if (el) {
      const progress = Math.min(1, Math.max(Math.abs(dx) / 140, dy / 80));
      el.style.transition = 'none';
      el.style.transform = `translate3d(${dx.toFixed(1)}px, ${dy.toFixed(1)}px, 0)`;
      el.style.opacity = String(Math.max(0.25, 1 - progress * 0.65));
    }
  };

  const handleToastPointerEnd = (event: React.PointerEvent<HTMLDivElement>) => {
    const swipe = swipeRef.current;
    if (!swipe || swipe.pointerId !== event.pointerId) {
      return;
    }
    swipeRef.current = null;
    try {
      if (event.currentTarget.hasPointerCapture(event.pointerId)) {
        event.currentTarget.releasePointerCapture(event.pointerId);
      }
    } catch {
      /* Ignore release errors */
    }
    if (!swipe.active) {
      return;
    }
    const dx = event.clientX - swipe.startX;
    const dy = Math.max(0, event.clientY - swipe.startY);
    if (event.type === 'pointerup' && (Math.abs(dx) > 56 || dy > 28)) {
      clearSwipeStyles();
      onDismiss();
      return;
    }
    const el = toastElRef.current;
    if (el) {
      el.style.transition = 'transform 180ms cubic-bezier(0.22, 1, 0.36, 1), opacity 160ms ease';
      el.style.transform = 'translate3d(0, 0, 0)';
      el.style.opacity = '';
    }
    if (typeof window !== 'undefined') {
      swipeTimerRef.current = window.setTimeout(() => {
        clearSwipeStyles();
        suppressClickRef.current = false;
      }, 190);
    }
  };

  const isEntering = Boolean(message);
  const activeText = message || exiting?.text || null;
  const activeTone: ToastTone = isEntering ? tone : exiting?.tone ?? tone;
  const isExiting = !isEntering && Boolean(exiting);
  const isHidden = !activeText;

  return (
    <div className="hg-toast-host" hidden={isHidden}>
      <div
        ref={toastElRef}
        key={isEntering ? toastKey : isExiting ? `exit-${toastKey}` : 'idle'}
        id={id}
        className={`hg-toast-banner toast-banner hg-toast-tone-${activeTone}${
          isEntering ? ' visible is-entering' : isExiting ? ' visible is-exiting' : ''
        }`}
        hidden={isHidden}
        aria-hidden={isExiting ? true : undefined}
        data-tone={activeTone}
        data-testid="hg-toast-banner"
        onPointerDown={handleToastPointerDown}
        onPointerMove={handleToastPointerMove}
        onPointerUp={handleToastPointerEnd}
        onPointerCancel={handleToastPointerEnd}
        onMouseEnter={() => {
          if (isEntering) {
            onHoverChange?.(true);
          }
        }}
        onMouseLeave={() => {
          onHoverChange?.(false);
        }}
        onFocus={() => {
          if (isEntering) {
            onFocusChange?.(true);
          }
        }}
        onBlur={(event) => {
          if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
            onFocusChange?.(false);
          }
        }}
        onKeyDown={(event) => {
          if (isEntering && event.key === 'Escape') {
            event.preventDefault();
            event.stopPropagation();
            onDismiss();
          }
        }}
        onClick={() => {
          if (suppressClickRef.current) {
            suppressClickRef.current = false;
            return;
          }
          if (isEntering) {
            onDismiss();
          }
        }}
      >
        <HyperGlassIcon name={TONE_ICON_MAP[activeTone]} size={18} className="hg-toast-icon" />
        <span className="hg-toast-text">{activeText ?? ''}</span>
        <button
          type="button"
          className="hg-toast-dismiss-btn"
          aria-label="关闭提示"
          data-testid="hg-toast-dismiss-btn"
          disabled={!isEntering}
          onClick={(event) => {
            event.stopPropagation();
            if (isEntering) {
              onDismiss();
            }
          }}
        >
          <HyperGlassIcon name="close" size={14} />
        </button>
      </div>
    </div>
  );
};
