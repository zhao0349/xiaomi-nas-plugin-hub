import { useCallback, useLayoutEffect, useRef, useState, type CSSProperties, type SyntheticEvent } from 'react';

export function useNvrPickerPosition(preferredHeight: number, useDialogBackdrop = false) {
  const anchor = useRef<HTMLDivElement>(null);
  const [clipParents, setClipParents] = useState<HTMLElement[] | null>(null);
  const [flip, setFlip] = useState(false);
  const [availableHeight, setAvailableHeight] = useState(preferredHeight);
  const [portalTarget, setPortalTarget] = useState<HTMLElement | null>(null);
  const [portalStyle, setPortalStyle] = useState<CSSProperties>();

  useLayoutEffect(() => {
    const element = anchor.current;
    if (!clipParents || !element) return;
    const viewport = window.visualViewport;
    const update = () => {
      let top = viewport?.offsetTop ?? 0;
      let bottom = top + (viewport?.height ?? window.innerHeight);
      for (const parent of clipParents) {
        const rect = parent.getBoundingClientRect();
        const scale = rect.height / parent.offsetHeight || 1;
        const innerTop = rect.top + parent.clientTop * scale;
        top = Math.max(top, innerTop);
        bottom = Math.min(bottom, innerTop + parent.clientHeight * scale);
      }
      const rect = element.getBoundingClientRect();
      if (rect.bottom <= top || rect.top >= bottom) {
        setClipParents(null);
        return;
      }
      const backdrop = portalTarget?.getBoundingClientRect();
      const scale = backdrop && portalTarget ? backdrop.height / portalTarget.offsetHeight || 1
        : rect.height / element.offsetHeight || 1;
      if (backdrop) {
        // Keep watching the scrollable dialog body for an offscreen anchor,
        // but the list itself can extend over the whole visible backdrop.
        top = Math.max(backdrop.top, viewport?.offsetTop ?? 0);
        bottom = Math.min(backdrop.bottom, (viewport?.offsetTop ?? 0) + (viewport?.height ?? window.innerHeight));
      }
      const above = (rect.top - top) / scale - 8;
      const below = (bottom - rect.bottom) / scale - 8;
      const upward = below < preferredHeight && above > below;
      setFlip(upward);
      setAvailableHeight(Math.max(0, Math.min(preferredHeight, upward ? above : below)));
      if (backdrop && portalTarget) {
        const sx = backdrop.width / portalTarget.offsetWidth || 1;
        setPortalStyle({
          left: (rect.left - backdrop.left) / sx, width: rect.width / sx, right: 'auto',
          top: upward ? 'auto' : (rect.bottom - backdrop.top) / scale + 6,
          bottom: upward ? (backdrop.bottom - rect.top) / scale + 6 : 'auto',
        });
      }
    };
    update();
    const observer = new ResizeObserver(update);
    observer.observe(element);
    for (const parent of clipParents) {
      observer.observe(parent);
      parent.addEventListener('scroll', update, { passive: true });
    }
    window.addEventListener('scroll', update, { passive: true });
    window.addEventListener('resize', update);
    viewport?.addEventListener('resize', update);
    viewport?.addEventListener('scroll', update);
    return () => {
      observer.disconnect();
      for (const parent of clipParents) parent.removeEventListener('scroll', update);
      window.removeEventListener('scroll', update);
      window.removeEventListener('resize', update);
      viewport?.removeEventListener('resize', update);
      viewport?.removeEventListener('scroll', update);
    };
  }, [clipParents, preferredHeight, portalTarget]);

  function show(event: SyntheticEvent) {
    // The native path crosses the market ShadowRoot and includes the host's scroll window.
    const path = event.nativeEvent.composedPath();
    if (useDialogBackdrop) setPortalTarget(anchor.current?.closest<HTMLElement>('.hg-modal-backdrop') ?? null);
    setClipParents(path.slice(path.indexOf(event.currentTarget) + 1).filter((node): node is HTMLElement =>
      (node as Node).nodeType === 1 && getComputedStyle(node as Element).overflowY !== 'visible'));
  }
  const hide = useCallback(() => setClipParents(null), []);
  return { anchor, open: clipParents !== null, show, hide, flip, availableHeight, portalTarget, portalStyle };
}
