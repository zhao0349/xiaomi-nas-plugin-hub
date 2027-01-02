import {
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
  type KeyboardEvent,
  type MouseEvent,
  type PointerEvent,
} from 'react';
import { HyperGlassIcon } from '../../../../frontend/src/components/HyperGlassIcon';
import {
  isTransientModalLayerTop,
  registerTransientModalLayer,
} from '../../../../frontend/src/components/useModalKeyboardFocus';
import {
  SPEED_HOVER_CLICK_GUARD_MS,
  SPEED_HOVER_CLOSE_MS,
} from './nvrPlayerShortcuts';

export interface NvrSpeedMenuProps {
  rate: number;
  rates: readonly number[];
  disabled?: boolean;
  testIdPrefix?: string;
  onSelectRate: (rate: number) => void;
  onOpenChange?: (open: boolean) => void;
  onInteraction?: () => void;
}

export function NvrSpeedMenu({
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
