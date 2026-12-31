import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { HTMLAttributes, ReactNode, Ref } from 'react';

export type ScrollableRegionTag = 'div' | 'p' | 'code';

export interface ScrollableRegionProps extends HTMLAttributes<HTMLElement> {
  /** Underlying HTML element tag to render. Defaults to `div`. */
  as?: ScrollableRegionTag;
  /** Localized accessible name applied via `aria-label` only when content overflows. */
  label: string;
  children?: ReactNode;
}

export interface OverflowMetrics {
  scrollHeight: number;
  clientHeight: number;
  scrollWidth: number;
  clientWidth: number;
}

export interface ResizeObserverLike {
  observe: (target: Element) => void;
  disconnect: () => void;
}

export type ResizeObserverCtorLike = new (callback: () => void) => ResizeObserverLike;

const useIsomorphicLayoutEffect = typeof window !== 'undefined' ? useLayoutEffect : useEffect;

export function isElementOverflowing(el: OverflowMetrics | null | undefined): boolean {
  if (!el) return false;
  return el.scrollHeight > el.clientHeight || el.scrollWidth > el.clientWidth;
}

export function assignRef<T>(ref: Ref<T> | undefined, value: T | null): void {
  if (!ref) return;
  if (typeof ref === 'function') {
    ref(value);
  } else {
    (ref as { current: T | null }).current = value;
  }
}

export function observeElementOverflow(
  el: (Element & OverflowMetrics) | null | undefined,
  onChange: (overflowing: boolean) => void,
  ResizeObserverCtor?: ResizeObserverCtorLike | null,
): () => void {
  if (!el) {
    onChange(false);
    return () => {};
  }

  const measure = () => {
    onChange(isElementOverflowing(el));
  };

  measure();

  const ObserverCtor = ResizeObserverCtor !== undefined
    ? ResizeObserverCtor
    : (typeof ResizeObserver === 'function' ? (ResizeObserver as unknown as ResizeObserverCtorLike) : null);

  if (!ObserverCtor) {
    return () => {};
  }

  const observer = new ObserverCtor(() => {
    measure();
  });
  observer.observe(el);

  return () => {
    observer.disconnect();
  };
}

export function getScrollableRegionAriaProps(
  overflowing: boolean,
  label: string,
): { tabIndex?: 0; role?: 'region'; 'aria-label'?: string } {
  if (!overflowing) return {};
  return {
    tabIndex: 0,
    role: 'region',
    'aria-label': label,
  };
}

/**
 * Shared scroll container that conditionally applies `tabIndex={0}`,
 * `role="region"`, and `aria-label` only when its content actually overflows.
 */
export const ScrollableRegion = React.forwardRef<HTMLElement, ScrollableRegionProps>(
  function ScrollableRegion(
    { as = 'div', label, className = '', children, ...rest },
    forwardedRef,
  ) {
    const localRef = useRef<HTMLElement | null>(null);
    const [overflowing, setOverflowing] = useState(false);

    const handleRef = useCallback((node: HTMLElement | null) => {
      localRef.current = node;
      assignRef(forwardedRef, node);
    }, [forwardedRef]);

    useIsomorphicLayoutEffect(() => {
      const node = localRef.current;
      return observeElementOverflow(node, (next) => {
        setOverflowing((prev) => (prev === next ? prev : next));
      });
    }, [as, children]);

    const combinedClassName = className
      ? `hg-scrollable-region ${className}`
      : 'hg-scrollable-region';

    return React.createElement(
      as,
      {
        ...rest,
        ref: handleRef,
        className: combinedClassName,
        ...getScrollableRegionAriaProps(overflowing, label),
      },
      children,
    );
  },
);
