import React, { useEffect, useRef, useState } from 'react';
import { HyperGlassIcon } from './HyperGlassIcon';

export interface ToastBannerProps {
  id?: string;
  message: string | null;
  toastKey: number;
  onDismiss: () => void;
}

const EXIT_DURATION_MS = 200;

export const ToastBanner: React.FC<ToastBannerProps> = ({
  id,
  message,
  toastKey,
  onDismiss,
}) => {
  const [exitingText, setExitingText] = useState<string | null>(null);
  const lastMessageRef = useRef<string | null>(null);
  const exitTimerRef = useRef<number | null>(null);

  useEffect(() => {
    if (exitTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(exitTimerRef.current);
      exitTimerRef.current = null;
    }

    if (message) {
      lastMessageRef.current = message;
      setExitingText(null);
      return;
    }

    const departing = lastMessageRef.current;
    lastMessageRef.current = null;
    if (!departing) {
      setExitingText(null);
      return;
    }

    const reduceMotion =
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (reduceMotion || typeof window === 'undefined') {
      setExitingText(null);
      return;
    }

    setExitingText(departing);
    exitTimerRef.current = window.setTimeout(() => {
      exitTimerRef.current = null;
      setExitingText(null);
    }, EXIT_DURATION_MS);
  }, [message, toastKey]);

  useEffect(
    () => () => {
      if (exitTimerRef.current !== null && typeof window !== 'undefined') {
        window.clearTimeout(exitTimerRef.current);
      }
    },
    [],
  );

  const isEntering = Boolean(message);
  const activeText = message || exitingText;
  const isExiting = !isEntering && Boolean(exitingText);
  const isHidden = !activeText;

  return (
    <div className="hg-toast-host" hidden={isHidden}>
      <div
        key={isEntering ? toastKey : isExiting ? `exit-${toastKey}` : 'idle'}
        id={id}
        className={`hg-toast-banner toast-banner${
          isEntering ? ' visible is-entering' : isExiting ? ' visible is-exiting' : ''
        }`}
        hidden={isHidden}
        data-testid="hg-toast-banner"
        onClick={() => {
          if (isEntering) {
            onDismiss();
          }
        }}
      >
        <HyperGlassIcon name="shield-check" size={18} />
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
