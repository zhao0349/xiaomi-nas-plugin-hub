import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import {
  computeDesktopPopoverLayout,
  measureDesktopPopoverContainerCoords,
  resolveDesktopPopoverFixedContainer,
} from '../lib/pluginWorkbenches';
import { resolvePickerPortalTarget } from './MobilePickerSheet';
import { isTransientModalLayerTop, registerTransientModalLayer } from './useModalKeyboardFocus';

export interface UseDesktopPopoverOptions {
  open: boolean;
  present?: boolean;
  layerId: string;
  containerRef: React.RefObject<HTMLElement | null>;
  triggerRef: React.RefObject<HTMLElement | null>;
  popoverRef: React.RefObject<HTMLElement | null>;
  minWidth: number;
  preferredMaxHeight: number;
  availableHeightCap?: number;
  outsideEvent: 'mousedown' | 'pointerdown';
  onOutsideDismiss: () => void;
  onEscapeDismiss: () => void;
  onOffscreenDismiss: () => void;
}

export interface UseDesktopPopoverResult {
  portalTarget: Element | DocumentFragment | null;
  inModalBackdrop: boolean;
  flipUpward: boolean;
  popoverStyle: React.CSSProperties;
}

export function useDesktopPopover({
  open,
  present = open,
  layerId,
  containerRef,
  triggerRef,
  popoverRef,
  minWidth,
  preferredMaxHeight,
  availableHeightCap,
  outsideEvent,
  onOutsideDismiss,
  onEscapeDismiss,
  onOffscreenDismiss,
}: UseDesktopPopoverOptions): UseDesktopPopoverResult {
  const [flipUpward, setFlipUpward] = useState(false);
  const [portalTarget, setPortalTarget] = useState<Element | DocumentFragment | null>(null);
  const [inModalBackdrop, setInModalBackdrop] = useState(false);
  const [popoverStyle, setPopoverStyle] = useState<React.CSSProperties>({});

  const onOutsideDismissRef = useRef(onOutsideDismiss);
  onOutsideDismissRef.current = onOutsideDismiss;
  const onEscapeDismissRef = useRef(onEscapeDismiss);
  onEscapeDismissRef.current = onEscapeDismiss;
  const onOffscreenDismissRef = useRef(onOffscreenDismiss);
  onOffscreenDismissRef.current = onOffscreenDismiss;

  // Close desktop popover on outside click (ShadowRoot & Portal safe) and capture Escape before parent modals
  useEffect(() => {
    if (!open) {
      return;
    }
    const unregisterPopoverLayer = registerTransientModalLayer(layerId);
    const rootNode = (containerRef.current?.getRootNode?.() ??
      (typeof document !== 'undefined' ? document : null)) as Document | ShadowRoot | null;
    const isInsidePicker = (event: Event) => {
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      const container = containerRef.current;
      const popover = popoverRef.current;
      const hitContainer = Boolean(
        container &&
          (path.includes(container) || (event.target instanceof Node && container.contains(event.target))),
      );
      const hitPopover = Boolean(
        popover &&
          (path.includes(popover) || (event.target instanceof Node && popover.contains(event.target))),
      );
      return hitContainer || hitPopover;
    };
    const handleRootOutside = (event: Event) => {
      if (!isInsidePicker(event)) {
        onOutsideDismissRef.current();
      }
    };
    const handleHostDocOutside = (event: Event) => {
      const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
      if (typeof ShadowRoot !== 'undefined' && rootNode instanceof ShadowRoot && path.includes(rootNode.host)) {
        return;
      }
      if (!isInsidePicker(event)) {
        onOutsideDismissRef.current();
      }
    };
    const handleCaptureKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && isTransientModalLayerTop(layerId)) {
        event.preventDefault();
        event.stopPropagation();
        onEscapeDismissRef.current();
      }
    };
    rootNode?.addEventListener(outsideEvent, handleRootOutside, true);
    const ownerDoc =
      typeof ShadowRoot !== 'undefined' && rootNode instanceof ShadowRoot ? rootNode.ownerDocument : null;
    ownerDoc?.addEventListener(outsideEvent, handleHostDocOutside, true);
    if (typeof window !== 'undefined') {
      window.addEventListener('keydown', handleCaptureKeyDown, true);
    }
    return () => {
      unregisterPopoverLayer();
      rootNode?.removeEventListener(outsideEvent, handleRootOutside, true);
      ownerDoc?.removeEventListener(outsideEvent, handleHostDocOutside, true);
      if (typeof window !== 'undefined') {
        window.removeEventListener('keydown', handleCaptureKeyDown, true);
      }
    };
  }, [containerRef, layerId, open, outsideEvent, popoverRef]);

  useLayoutEffect(() => {
    if (!present) {
      setPortalTarget(null);
      setInModalBackdrop(false);
      setFlipUpward(false);
      setPopoverStyle({});
      return;
    }
    if (!open) {
      // Freeze the popover at its last anchor position during exit animation.
      return;
    }
    const triggerEl = triggerRef.current;
    const containerEl = containerRef.current;
    if (!triggerEl || !containerEl || typeof window === 'undefined') {
      return;
    }
    const modalBackdrop = containerEl.closest?.('.hg-modal-backdrop') as HTMLElement | null;
    const target = modalBackdrop ?? resolvePickerPortalTarget(containerEl);
    setPortalTarget(target);
    setInModalBackdrop(Boolean(modalBackdrop));

    const clipAncestors: HTMLElement[] = [];
    let cursor: Node | null = containerEl.parentNode;
    while (cursor) {
      if (cursor instanceof Element) {
        if (cursor !== document.documentElement && cursor !== document.body) {
          const style = getComputedStyle(cursor);
          if (style.overflowX !== 'visible' || style.overflowY !== 'visible') {
            clipAncestors.push(cursor as HTMLElement);
          }
        }
        cursor = cursor.parentNode;
      } else if (typeof ShadowRoot !== 'undefined' && cursor instanceof ShadowRoot) {
        cursor = cursor.host;
      } else {
        cursor = cursor.parentNode;
      }
    }

    const viewport = window.visualViewport;
    let seenOnscreen = false;
    const updatePosition = () => {
      const vpLeft = viewport?.offsetLeft ?? 0;
      const vpTop = viewport?.offsetTop ?? 0;
      const vpRight = vpLeft + (viewport?.width ?? window.innerWidth);
      const vpBottom = vpTop + (viewport?.height ?? window.innerHeight);

      let clipLeft = vpLeft;
      let clipTop = vpTop;
      let clipRight = vpRight;
      let clipBottom = vpBottom;

      let placeLeft = vpLeft;
      let placeTop = vpTop;
      let placeRight = vpRight;
      let placeBottom = vpBottom;

      for (const ancestor of clipAncestors) {
        const rect = ancestor.getBoundingClientRect();
        const style = getComputedStyle(ancestor);
        const sx = rect.width / ancestor.offsetWidth || 1;
        const sy = rect.height / ancestor.offsetHeight || 1;
        const innerLeft = rect.left + ancestor.clientLeft * sx;
        const innerRight = innerLeft + ancestor.clientWidth * sx;
        const innerTop = rect.top + ancestor.clientTop * sy;
        const innerBottom = innerTop + ancestor.clientHeight * sy;

        if (style.overflowX !== 'visible') {
          clipLeft = Math.max(clipLeft, innerLeft);
          clipRight = Math.min(clipRight, innerRight);
        }
        if (style.overflowY !== 'visible') {
          clipTop = Math.max(clipTop, innerTop);
          clipBottom = Math.min(clipBottom, innerBottom);
        }

        if (modalBackdrop && !modalBackdrop.contains(ancestor) && ancestor !== modalBackdrop) {
          if (style.overflowX !== 'visible') {
            placeLeft = Math.max(placeLeft, innerLeft);
            placeRight = Math.min(placeRight, innerRight);
          }
          if (style.overflowY !== 'visible') {
            placeTop = Math.max(placeTop, innerTop);
            placeBottom = Math.min(placeBottom, innerBottom);
          }
        }
      }

      if (!modalBackdrop) {
        const shellRoot =
          (containerEl.closest('.hg-app-shell') as ParentNode | null) ??
          (containerEl.getRootNode() instanceof ShadowRoot
            ? (containerEl.getRootNode() as ShadowRoot)
            : containerEl.ownerDocument);
        const topbars = shellRoot?.querySelectorAll<HTMLElement>('.hg-topbar') ?? [];
        const triggerRectPreview = triggerEl.getBoundingClientRect();
        for (const bar of topbars) {
          if (bar.contains(containerEl) || bar.closest('[hidden]') || bar.offsetHeight <= 0) {
            continue;
          }
          if (getComputedStyle(bar).position !== 'sticky') {
            continue;
          }
          const barRect = bar.getBoundingClientRect();
          if (
            barRect.bottom > clipTop &&
            barRect.top <= clipTop + 8 &&
            barRect.right > triggerRectPreview.left &&
            barRect.left < triggerRectPreview.right
          ) {
            clipTop = Math.max(clipTop, barRect.bottom);
            placeTop = Math.max(placeTop, barRect.bottom);
          }
        }
      }

      let containerCoords = {
        left: 0,
        top: 0,
        right: window.innerWidth,
        bottom: window.innerHeight,
        scaleX: 1,
        scaleY: 1,
      };
      const fixedContainer = resolveDesktopPopoverFixedContainer(modalBackdrop, target);
      if (fixedContainer) {
        const measured = measureDesktopPopoverContainerCoords(fixedContainer);
        placeLeft = Math.max(placeLeft, measured.left);
        placeTop = Math.max(placeTop, measured.top);
        placeRight = Math.min(placeRight, measured.right);
        placeBottom = Math.min(placeBottom, measured.bottom);
        containerCoords = measured;
      }

      const trigRect = triggerEl.getBoundingClientRect();
      const layout = computeDesktopPopoverLayout(
        {
          left: trigRect.left,
          top: trigRect.top,
          right: trigRect.right,
          bottom: trigRect.bottom,
          width: trigRect.width,
          height: trigRect.height,
        },
        { left: clipLeft, top: clipTop, right: clipRight, bottom: clipBottom },
        { left: placeLeft, top: placeTop, right: placeRight, bottom: placeBottom },
        {
          minWidth,
          preferredMaxHeight,
          container: containerCoords,
        },
      );

      if (layout.offscreen) {
        if (seenOnscreen) {
          onOffscreenDismissRef.current();
          return;
        }
      } else {
        seenOnscreen = true;
      }

      const cappedHeight =
        typeof availableHeightCap === 'number' && Number.isFinite(availableHeightCap)
          ? Math.max(0, Math.min(layout.maxHeight, availableHeightCap))
          : layout.maxHeight;

      const triggerCenterX =
        (trigRect.left + trigRect.width / 2 - containerCoords.left) / containerCoords.scaleX;
      const originX = Math.round(
        Math.min(Math.max(triggerCenterX - layout.left, 16), Math.max(16, layout.width - 16)),
      );
      const transformOrigin = `${originX}px ${layout.flipUpward ? '100%' : '0%'}`;

      setFlipUpward(layout.flipUpward);
      setPopoverStyle({
        left: `${layout.left}px`,
        width: `${layout.width}px`,
        top: layout.top !== null ? `${layout.top}px` : 'auto',
        bottom: layout.bottom !== null ? `${layout.bottom}px` : 'auto',
        maxHeight: `${cappedHeight}px`,
        transformOrigin,
      });
    };

    updatePosition();
    const observer = new ResizeObserver(updatePosition);
    observer.observe(triggerEl);
    for (const ancestor of clipAncestors) {
      observer.observe(ancestor);
      ancestor.addEventListener('scroll', updatePosition, { passive: true });
    }
    window.addEventListener('scroll', updatePosition, { passive: true });
    window.addEventListener('resize', updatePosition);
    viewport?.addEventListener('resize', updatePosition);
    viewport?.addEventListener('scroll', updatePosition);
    return () => {
      observer.disconnect();
      for (const ancestor of clipAncestors) {
        ancestor.removeEventListener('scroll', updatePosition);
      }
      window.removeEventListener('scroll', updatePosition);
      window.removeEventListener('resize', updatePosition);
      viewport?.removeEventListener('resize', updatePosition);
      viewport?.removeEventListener('scroll', updatePosition);
    };
  }, [availableHeightCap, containerRef, minWidth, open, preferredMaxHeight, present, triggerRef]);

  return {
    portalTarget,
    inModalBackdrop,
    flipUpward,
    popoverStyle,
  };
}
