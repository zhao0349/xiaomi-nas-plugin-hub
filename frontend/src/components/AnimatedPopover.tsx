import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { prefersReducedMotion } from '../lib/pluginWorkbenches';

const POPOVER_EXIT_FALLBACK_MS = 180;
const useIsomorphicLayoutEffect = typeof document !== 'undefined' ? useLayoutEffect : useEffect;

export interface UsePopoverPresenceResult {
  rendered: boolean;
  closing: boolean;
  handleAnimationEnd: React.AnimationEventHandler<HTMLElement>;
}

/**
 * Shared enter/exit presence hook for anchor-origin animated popovers.
 * Immediately marks the popover as closing on `isOpen -> false`, blurs any
 * focused descendant, keeps the node mounted only for the exit animation
 * (with a 180ms fallback timer), and short-circuits under reduced motion / SSR.
 */
export function usePopoverPresence(
  isOpen: boolean,
  popoverRef: React.RefObject<HTMLElement | null>,
): UsePopoverPresenceResult {
  const closeTimerRef = useRef<number | null>(null);
  const closingRef = useRef(false);
  const [rendered, setRendered] = useState(isOpen);
  const [closing, setClosing] = useState(false);

  if (isOpen && (!rendered || closing)) {
    setRendered(true);
    setClosing(false);
  }

  const clearCloseTimer = useCallback(() => {
    if (closeTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  const finishClosing = useCallback(() => {
    clearCloseTimer();
    if (!closingRef.current) {
      return;
    }
    closingRef.current = false;
    setClosing(false);
    setRendered(false);
  }, [clearCloseTimer]);

  useEffect(() => clearCloseTimer, [clearCloseTimer]);

  useIsomorphicLayoutEffect(() => {
    clearCloseTimer();
    if (isOpen) {
      closingRef.current = false;
      return;
    }
    if (!rendered) {
      closingRef.current = false;
      return;
    }
    if (typeof window === 'undefined' || prefersReducedMotion()) {
      closingRef.current = false;
      setClosing(false);
      setRendered(false);
      return;
    }
    const el = popoverRef.current;
    if (el) {
      const rootNode = el.getRootNode?.() as (Document | ShadowRoot) | undefined;
      const activeEl = ((rootNode && 'activeElement' in rootNode ? rootNode.activeElement : null) ??
        document.activeElement) as HTMLElement | null;
      if (activeEl && el.contains(activeEl) && typeof activeEl.blur === 'function') {
        activeEl.blur();
      }
    }
    closingRef.current = true;
    setClosing(true);
    closeTimerRef.current = window.setTimeout(finishClosing, POPOVER_EXIT_FALLBACK_MS);
  }, [isOpen, rendered, popoverRef, clearCloseTimer, finishClosing]);

  const handleAnimationEnd = useCallback(
    (event: React.AnimationEvent<HTMLElement>) => {
      if (closingRef.current && event.target === event.currentTarget) {
        finishClosing();
      }
    },
    [finishClosing],
  );

  return { rendered, closing, handleAnimationEnd };
}

export interface AnimatedPopoverProps {
  isOpen: boolean;
  id?: string;
  className: string;
  style?: React.CSSProperties;
  role: 'menu' | 'dialog' | 'region';
  ariaLabel?: string;
  tabIndex?: number;
  testId?: string;
  popoverRef?: React.RefObject<HTMLDivElement | null>;
  onKeyDown?: React.KeyboardEventHandler<HTMLDivElement>;
  children?: React.ReactNode;
}

/**
 * Shared anchor-origin animated popover container implementing Miuix GlassPopup
 * spring enter and smooth fade-scale exit while releasing semantic roles and
 * keyboard/pointer interaction immediately when closing begins.
 */
export const AnimatedPopover: React.FC<AnimatedPopoverProps> = ({
  isOpen,
  id,
  className,
  style,
  role,
  ariaLabel,
  tabIndex,
  testId,
  popoverRef,
  onKeyDown,
  children,
}) => {
  const localRef = useRef<HTMLDivElement | null>(null);
  const { rendered, closing, handleAnimationEnd } = usePopoverPresence(isOpen, localRef);

  const assignRefs = useCallback(
    (node: HTMLDivElement | null) => {
      localRef.current = node;
      if (popoverRef) {
        popoverRef.current = node;
      }
    },
    [popoverRef],
  );

  if (!rendered) {
    return null;
  }

  return (
    <div
      ref={assignRefs}
      id={closing ? undefined : id}
      className={`${className}${closing ? ' is-closing' : ''}`}
      style={style}
      role={closing ? 'presentation' : role}
      aria-label={closing ? undefined : ariaLabel}
      aria-hidden={closing ? 'true' : undefined}
      inert={closing || undefined}
      tabIndex={closing ? undefined : tabIndex}
      data-testid={testId}
      onKeyDown={closing ? undefined : onKeyDown}
      onAnimationEnd={handleAnimationEnd}
    >
      {children}
    </div>
  );
};
