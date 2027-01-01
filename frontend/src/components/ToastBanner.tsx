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
    },
    [],
  );

  const isEntering = Boolean(message);
  const activeText = message || exiting?.text || null;
  const activeTone: ToastTone = isEntering ? tone : exiting?.tone ?? tone;
  const isExiting = !isEntering && Boolean(exiting);
  const isHidden = !activeText;
  const isAlert = activeTone === 'error' || activeTone === 'warn';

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
        role={isEntering ? (isAlert ? 'alert' : 'status') : undefined}
        aria-live={isEntering ? (isAlert ? 'assertive' : 'polite') : undefined}
        data-tone={activeTone}
        data-testid="hg-toast-banner"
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
