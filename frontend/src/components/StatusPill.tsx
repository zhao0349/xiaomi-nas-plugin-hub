import React, { useCallback, useEffect, useId, useReducer, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import {
  INITIAL_STATUS_PILL_TOOLTIP_STATE,
  isStatusPillTooltipOpen,
  reduceStatusPillTooltipState,
} from '../lib/statusPillState';
import { useDesktopPopover } from './useDesktopPopover';
import { usePopoverPresence } from './AnimatedPopover';

const TOOLTIP_LEAVE_DELAY_MS = 150;

export type StatusPillMode = 'static' | 'tooltip' | 'disclosure';

export interface AccessibleTooltipProps {
  open: boolean;
  id: string;
  layerId: string;
  role: 'tooltip' | 'region';
  ariaLabel?: string;
  testId?: string;
  className?: string;
  containerRef: React.RefObject<HTMLElement | null>;
  triggerRef: React.RefObject<HTMLElement | null>;
  minWidth?: number;
  preferredMaxHeight?: number;
  onOutsideDismiss: () => void;
  onEscapeDismiss: () => void;
  onOffscreenDismiss: () => void;
  onPointerEnter?: React.PointerEventHandler<HTMLDivElement>;
  onPointerLeave?: React.PointerEventHandler<HTMLDivElement>;
  onMouseEnter?: React.MouseEventHandler<HTMLDivElement>;
  onMouseLeave?: React.MouseEventHandler<HTMLDivElement>;
  children: React.ReactNode;
}

export const AccessibleTooltip: React.FC<AccessibleTooltipProps> = ({
  open,
  id,
  layerId,
  role,
  ariaLabel,
  testId,
  className = '',
  containerRef,
  triggerRef,
  minWidth = 220,
  preferredMaxHeight = 280,
  onOutsideDismiss,
  onEscapeDismiss,
  onOffscreenDismiss,
  onPointerEnter,
  onPointerLeave,
  onMouseEnter,
  onMouseLeave,
  children,
}) => {
  const popoverRef = useRef<HTMLDivElement | null>(null);
  const { rendered, closing, handleAnimationEnd } = usePopoverPresence(open, popoverRef);
  const { portalTarget, inModalBackdrop, flipUpward, popoverStyle } = useDesktopPopover({
    open,
    present: rendered,
    layerId,
    containerRef,
    triggerRef,
    popoverRef,
    minWidth,
    preferredMaxHeight,
    outsideEvent: 'pointerdown',
    onOutsideDismiss,
    onEscapeDismiss,
    onOffscreenDismiss,
  });

  if (!rendered) {
    return null;
  }

  const popupClasses = [
    'hg-status-popover',
    role === 'tooltip' ? 'is-tooltip' : 'is-disclosure',
    portalTarget ? 'is-portaled' : '',
    inModalBackdrop ? 'in-modal-backdrop' : '',
    flipUpward ? 'is-flipped-up' : '',
    closing ? 'is-closing' : '',
    className,
  ]
    .filter(Boolean)
    .join(' ');

  const node = (
    <div
      ref={popoverRef}
      id={closing ? undefined : id}
      role={closing ? 'presentation' : role}
      aria-label={closing ? undefined : role === 'region' ? ariaLabel : undefined}
      aria-hidden={closing ? 'true' : undefined}
      inert={closing || undefined}
      className={popupClasses}
      style={portalTarget ? popoverStyle : undefined}
      data-testid={testId}
      onPointerEnter={closing ? undefined : onPointerEnter}
      onPointerLeave={closing ? undefined : onPointerLeave}
      onMouseEnter={closing ? undefined : onMouseEnter}
      onMouseLeave={closing ? undefined : onMouseLeave}
      onAnimationEnd={handleAnimationEnd}
    >
      {children}
    </div>
  );

  return portalTarget ? createPortal(node, portalTarget) : node;
};

export interface StatusPillProps {
  mode?: StatusPillMode;
  className?: string;
  anchorClassName?: string;
  popoverClassName?: string;
  testId?: string;
  popoverTestId?: string;
  popoverLabel?: string;
  popoverMinWidth?: number;
  popoverMaxHeight?: number;
  defaultOpen?: boolean;
  content?: React.ReactNode;
  children: React.ReactNode;
}

export const StatusPill: React.FC<StatusPillProps> = ({
  mode,
  className = '',
  anchorClassName = '',
  popoverClassName = '',
  testId,
  popoverTestId,
  popoverLabel,
  popoverMinWidth,
  popoverMaxHeight,
  defaultOpen = false,
  content,
  children,
}) => {
  const resolvedMode: StatusPillMode = mode ?? (content ? 'tooltip' : 'static');
  const generatedId = useId();
  const popupId = `hg-status-pill-popup-${generatedId}`;
  const layerId = `status-pill-${generatedId}`;

  const containerRef = useRef<HTMLSpanElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const leaveTimerRef = useRef<number | null>(null);
  const pointerDownRef = useRef(false);

  const [disclosureOpen, setDisclosureOpen] = useState(defaultOpen);
  const [tooltipState, dispatchTooltip] = useReducer(reduceStatusPillTooltipState, {
    ...INITIAL_STATUS_PILL_TOOLTIP_STATE,
    clicked: defaultOpen,
  });

  const clearLeaveTimer = useCallback(() => {
    if (leaveTimerRef.current !== null && typeof window !== 'undefined') {
      window.clearTimeout(leaveTimerRef.current);
      leaveTimerRef.current = null;
    }
  }, []);

  useEffect(() => clearLeaveTimer, [clearLeaveTimer]);

  const scheduleTooltipLeave = useCallback(() => {
    clearLeaveTimer();
    if (typeof window === 'undefined') {
      dispatchTooltip({ type: 'pointerLeave' });
      return;
    }
    leaveTimerRef.current = window.setTimeout(() => {
      leaveTimerRef.current = null;
      dispatchTooltip({ type: 'pointerLeave' });
    }, TOOLTIP_LEAVE_DELAY_MS);
  }, [clearLeaveTimer]);

  if (resolvedMode === 'static' || !content) {
    return (
      <span className={className || undefined} data-testid={testId}>
        {children}
      </span>
    );
  }

  const isTooltip = resolvedMode === 'tooltip';
  const isOpen = isTooltip ? isStatusPillTooltipOpen(tooltipState) : disclosureOpen;
  const triggerClasses = ['hg-status-pill-btn', className, isOpen ? 'is-open' : '']
    .filter(Boolean)
    .join(' ');
  const anchorClasses = ['hg-status-pill-anchor', anchorClassName].filter(Boolean).join(' ');

  const handleOutsideDismiss = () => {
    clearLeaveTimer();
    pointerDownRef.current = false;
    if (isTooltip) {
      dispatchTooltip({ type: 'outsideDismiss' });
    } else {
      setDisclosureOpen(false);
    }
  };

  const handleEscapeDismiss = () => {
    clearLeaveTimer();
    if (isTooltip) {
      // WCAG 2.2 SC 1.4.13: Dismiss without moving keyboard focus or pointer position.
      dispatchTooltip({ type: 'escapeDismiss' });
    } else {
      setDisclosureOpen(false);
      triggerRef.current?.focus({ preventScroll: true });
    }
  };

  const handleOffscreenDismiss = () => {
    clearLeaveTimer();
    pointerDownRef.current = false;
    if (isTooltip) {
      dispatchTooltip({ type: 'outsideDismiss' });
    } else {
      setDisclosureOpen(false);
    }
  };

  const handleHoverEnter = (pointerType?: string) => {
    if (!isTooltip || pointerType === 'touch') {
      return;
    }
    clearLeaveTimer();
    dispatchTooltip({ type: 'pointerEnter' });
  };

  const handleHoverLeave = (pointerType?: string) => {
    if (!isTooltip || pointerType === 'touch') {
      return;
    }
    scheduleTooltipLeave();
  };

  return (
    <span ref={containerRef} className={anchorClasses}>
      <button
        ref={triggerRef}
        type="button"
        className={triggerClasses}
        aria-expanded={isTooltip ? undefined : isOpen}
        aria-controls={isTooltip ? undefined : popupId}
        aria-describedby={isTooltip && isOpen ? popupId : undefined}
        data-testid={testId}
        onPointerDown={() => {
          pointerDownRef.current = true;
        }}
        onPointerCancel={() => {
          pointerDownRef.current = false;
        }}
        onPointerEnter={(event) => handleHoverEnter(event.pointerType)}
        onPointerLeave={(event) => handleHoverLeave(event.pointerType)}
        onFocus={() => {
          if (pointerDownRef.current) {
            return;
          }
          if (isTooltip) {
            dispatchTooltip({ type: 'focus' });
          }
        }}
        onBlur={(event) => {
          pointerDownRef.current = false;
          if (!isTooltip) {
            return;
          }
          const nextTarget = event.relatedTarget as Node | null;
          if (nextTarget && containerRef.current?.contains(nextTarget)) {
            return;
          }
          dispatchTooltip({ type: 'blur' });
        }}
        onClick={() => {
          pointerDownRef.current = false;
          if (isTooltip) {
            dispatchTooltip({ type: 'toggleClick' });
          } else {
            setDisclosureOpen((prev) => !prev);
          }
        }}
      >
        {children}
      </button>

      <AccessibleTooltip
        open={isOpen}
        id={popupId}
        layerId={layerId}
        role={isTooltip ? 'tooltip' : 'region'}
        ariaLabel={popoverLabel}
        testId={popoverTestId}
        className={popoverClassName}
        containerRef={containerRef}
        triggerRef={triggerRef}
        minWidth={popoverMinWidth ?? (isTooltip ? 220 : 272)}
        preferredMaxHeight={popoverMaxHeight ?? 280}
        onOutsideDismiss={handleOutsideDismiss}
        onEscapeDismiss={handleEscapeDismiss}
        onOffscreenDismiss={handleOffscreenDismiss}
        onPointerEnter={(event) => handleHoverEnter(event.pointerType)}
        onPointerLeave={(event) => handleHoverLeave(event.pointerType)}
      >
        {content}
      </AccessibleTooltip>
    </span>
  );
};
