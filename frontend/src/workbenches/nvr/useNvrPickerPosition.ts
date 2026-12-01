import { useCallback, useLayoutEffect, useRef, useState, type SyntheticEvent } from 'react';

export function useNvrPickerPosition(preferredHeight: number) {
  const anchor = useRef<HTMLDivElement>(null);
  const [clipParents, setClipParents] = useState<HTMLElement[] | null>(null);
  const [flip, setFlip] = useState(false);
  const [availableHeight, setAvailableHeight] = useState(preferredHeight);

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
      const scale = rect.height / element.offsetHeight || 1;
      const above = (rect.top - top) / scale - 8;
      const below = (bottom - rect.bottom) / scale - 8;
      const upward = below < preferredHeight && above > below;
      setFlip(upward);
      setAvailableHeight(Math.max(0, Math.min(preferredHeight, upward ? above : below)));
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
  }, [clipParents, preferredHeight]);

  function show(event: SyntheticEvent) {
    // The native path crosses the market ShadowRoot and includes the host's scroll window.
    const path = event.nativeEvent.composedPath();
    setClipParents(path.slice(path.indexOf(event.currentTarget) + 1).filter((node): node is HTMLElement =>
      (node as Node).nodeType === 1 && getComputedStyle(node as Element).overflowY !== 'visible'));
  }
  const hide = useCallback(() => setClipParents(null), []);
  return { anchor, open: clipParents !== null, show, hide, flip, availableHeight };
}
