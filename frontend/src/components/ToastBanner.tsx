import React, { useEffect, useRef, useState } from 'react';
import { HyperGlassIcon, type HyperGlassIconName } from './HyperGlassIcon';
import type { ToastTone } from '../lib/notificationCenter';
import './ToastBanner.css';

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
      onHoverChange?.(false);
      onFocusChange?.(false);
    },
    [onFocusChange, onHoverChange],
  );

  const isEntering = Boolean(message);
  const activeText = message || exiting?.text || null;
  const activeTone: ToastTone = isEntering ? tone : exiting?.tone ?? tone;
  const isExiting = !isEntering && Boolean(exiting);
  const isHidden = !activeText;

  return (
    <div className="hg-toast-host" hidden={isHidden}>
      <div
        key={isEntering ? toastKey : isExiting ? `exit-${toastKey}` : 'idle'}
        id={id}
        className={`hg-toast-banner toast-banner hg-toast-tone-${activeTone}${
          isEntering ? ' visible is-entering' : isExiting ? ' visible is-exiting' : ''
        }`}
        hidden={isHidden}
        aria-hidden={isExiting ? true : undefined}
        data-tone={activeTone}
        data-testid="hg-toast-banner"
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
