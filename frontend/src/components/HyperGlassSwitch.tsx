import React, { useEffect, useRef, useState } from 'react';

export const SWITCH_THUMB_TRAVEL_PX = 20;
export const SWITCH_DRAG_THRESHOLD_PX = 4;

/**
 * Resolves clamped thumb offset (0..SWITCH_THUMB_TRAVEL_PX) while horizontally dragging a switch.
 */
export function resolveSwitchDragPosition(startChecked: boolean, deltaX: number): number {
  const origin = startChecked ? SWITCH_THUMB_TRAVEL_PX : 0;
  if (!Number.isFinite(deltaX)) {
    return origin;
  }
  return Math.max(0, Math.min(SWITCH_THUMB_TRAVEL_PX, origin + deltaX));
}

/**
 * Resolves the committed boolean state from a completed drag offset.
 */
export function resolveSwitchDragCommit(dragX: number): boolean {
  if (!Number.isFinite(dragX)) {
    return false;
  }
  return dragX >= SWITCH_THUMB_TRAVEL_PX / 2;
}

export interface HyperGlassSwitchProps {
  id?: string;
  testId?: string;
  checked: boolean;
  disabled?: boolean;
  ariaLabel?: string;
  ariaDescribedBy?: string;
  onChange: (checked: boolean) => void;
  controlClassName?: string;
  inputClassName?: string;
  trackClassName?: string;
}

interface DragSession {
  pointerId: number;
  startX: number;
  startChecked: boolean;
  moved: boolean;
  currentX: number;
}

export const HyperGlassSwitch: React.FC<HyperGlassSwitchProps> = ({
  id,
  testId,
  checked,
  disabled = false,
  ariaLabel,
  ariaDescribedBy,
  onChange,
  controlClassName,
  inputClassName,
  trackClassName,
}) => {
  const [dragX, setDragX] = useState<number | null>(null);
  const dragRef = useRef<DragSession | null>(null);
  const suppressClickRef = useRef(false);
  const suppressResetTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (suppressResetTimerRef.current !== null) {
        window.clearTimeout(suppressResetTimerRef.current);
      }
    };
  }, []);

  const clearSuppressTimer = () => {
    if (suppressResetTimerRef.current !== null) {
      window.clearTimeout(suppressResetTimerRef.current);
      suppressResetTimerRef.current = null;
    }
  };

  const handlePointerDown = (event: React.PointerEvent<HTMLSpanElement>) => {
    if (disabled) {
      return;
    }
    if (event.pointerType === 'mouse' && event.button !== 0) {
      return;
    }
    dragRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startChecked: checked,
      moved: false,
      currentX: checked ? SWITCH_THUMB_TRAVEL_PX : 0,
    };
  };

  const handlePointerMove = (event: React.PointerEvent<HTMLSpanElement>) => {
    const session = dragRef.current;
    if (!session || session.pointerId !== event.pointerId) {
      return;
    }
    const deltaX = event.clientX - session.startX;
    if (!session.moved && Math.abs(deltaX) < SWITCH_DRAG_THRESHOLD_PX) {
      return;
    }
    if (!session.moved) {
      session.moved = true;
      try {
        event.currentTarget.setPointerCapture(event.pointerId);
      } catch {
        // Ignore capture failures in synthetic pointer environments
      }
    }
    const nextX = resolveSwitchDragPosition(session.startChecked, deltaX);
    session.currentX = nextX;
    setDragX(nextX);
  };

  const finishDrag = (event: React.PointerEvent<HTMLSpanElement>, commit: boolean) => {
    const session = dragRef.current;
    if (!session || session.pointerId !== event.pointerId) {
      return;
    }
    dragRef.current = null;
    if (session.moved) {
      try {
        if (event.currentTarget.hasPointerCapture(event.pointerId)) {
          event.currentTarget.releasePointerCapture(event.pointerId);
        }
      } catch {
        // Ignore capture release errors
      }
      setDragX(null);
      suppressClickRef.current = true;
      clearSuppressTimer();
      suppressResetTimerRef.current = window.setTimeout(() => {
        suppressClickRef.current = false;
        suppressResetTimerRef.current = null;
      }, 0);
      if (commit && !disabled) {
        const nextChecked = resolveSwitchDragCommit(session.currentX);
        if (nextChecked !== session.startChecked) {
          onChange(nextChecked);
        }
      }
    }
  };

  const handleInputClick = (event: React.MouseEvent<HTMLInputElement>) => {
    if (suppressClickRef.current) {
      suppressClickRef.current = false;
      clearSuppressTimer();
      event.preventDefault();
    }
  };

  const dragStyle =
    dragX !== null
      ? ({ '--hg-switch-drag-x': `${dragX}px` } as React.CSSProperties)
      : undefined;

  const controlClasses = ['hg-switch-control'];
  if (dragX !== null) {
    controlClasses.push('is-dragging');
  }
  if (controlClassName) {
    controlClasses.push(controlClassName);
  }

  const inputClasses = ['hg-switch-input'];
  if (inputClassName) {
    inputClasses.push(inputClassName);
  }

  const trackClasses = ['hg-switch-track'];
  if (trackClassName) {
    trackClasses.push(trackClassName);
  }

  return (
    <span
      className={controlClasses.join(' ')}
      style={dragStyle}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={(event) => finishDrag(event, true)}
      onPointerCancel={(event) => finishDrag(event, false)}
    >
      <input
        id={id}
        data-testid={testId}
        type="checkbox"
        role="switch"
        aria-label={ariaLabel}
        aria-describedby={ariaDescribedBy}
        className={inputClasses.join(' ')}
        checked={checked}
        disabled={disabled}
        onClick={handleInputClick}
        onChange={(event) => onChange(event.target.checked)}
      />
      <span className={trackClasses.join(' ')} aria-hidden="true" />
    </span>
  );
};

export interface HyperGlassSwitchFieldProps extends HyperGlassSwitchProps {
  id: string;
  label: React.ReactNode;
  labelClassName?: string;
}

export const HyperGlassSwitchField: React.FC<HyperGlassSwitchFieldProps> = ({
  id,
  label,
  labelClassName,
  ariaLabel,
  ...switchProps
}) => (
  <label className={labelClassName} htmlFor={id}>
    {label}
    <HyperGlassSwitch
      id={id}
      ariaLabel={ariaLabel ?? (typeof label === 'string' ? label : undefined)}
      {...switchProps}
    />
  </label>
);
