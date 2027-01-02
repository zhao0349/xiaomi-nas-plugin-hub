export interface ScrollbarCompensationResult {
  scrollbarWidth: number;
  nextPaddingRightPx: number;
}

export function computeScrollbarCompensation(
  viewportWidth: number,
  clientWidth: number,
  existingPaddingRightPx = 0,
): ScrollbarCompensationResult {
  const safeViewport = Number.isFinite(viewportWidth) ? viewportWidth : 0;
  const safeClient = Number.isFinite(clientWidth) ? clientWidth : 0;
  const scrollbarWidth = Math.max(0, Math.round(safeViewport - safeClient));
  const safeExisting = Number.isFinite(existingPaddingRightPx)
    ? Math.max(0, existingPaddingRightPx)
    : 0;
  return {
    scrollbarWidth,
    nextPaddingRightPx: safeExisting + scrollbarWidth,
  };
}

export function hasStableScrollbarGutter(raw: string | undefined | null): boolean {
  return typeof raw === 'string' && /\bstable\b/.test(raw);
}

export interface ScrollLockTargetLike {
  nodeName?: string;
  clientWidth: number;
  offsetWidth?: number;
  getBoundingClientRect?: () => unknown;
  style: {
    overflow: string;
    overflowY?: string;
    paddingRight: string;
    setProperty?: (name: string, value: string) => void;
    removeProperty?: (name: string) => void;
    getPropertyValue?: (name: string) => string;
  };
  ownerDocument?: {
    documentElement?: {
      clientWidth: number;
      style: {
        setProperty: (name: string, value: string) => void;
        removeProperty: (name: string) => void;
        getPropertyValue: (name: string) => string;
      };
    } | null;
    body?: ScrollLockTargetLike | null;
    defaultView?: {
      innerWidth: number;
      getComputedStyle?: (el: unknown) => { paddingRight?: string; scrollbarGutter?: string };
    } | null;
  } | null;
}

interface LockEntry {
  count: number;
  prevOverflow: string;
  prevOverflowY: string;
  prevPaddingRight: string;
  prevScrollbarComp: string;
  scrollbarWidth: number;
}

function parsePaddingPx(raw: string | undefined | null): number {
  if (!raw) {
    return 0;
  }
  const parsed = Number.parseFloat(String(raw));
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 0;
}

export function resolveScrollLockTarget(
  originEl?: Element | HTMLElement | null,
): HTMLElement | null {
  if (originEl && typeof (originEl as HTMLElement).closest === 'function') {
    const desktopContainer = (originEl as HTMLElement).closest<HTMLElement>(
      '[data-hg-scroll-container="true"]',
    );
    if (desktopContainer) {
      return desktopContainer;
    }
    // Portaled modals and sheets sit under .hg-app-shell outside .hg-desktop-scrollport.
    const appShellScrollport = (originEl as HTMLElement)
      .closest<HTMLElement>('.hg-app-shell')
      ?.querySelector<HTMLElement>('[data-hg-scroll-container="true"]');
    if (appShellScrollport) {
      return appShellScrollport;
    }
  }
  if (typeof document !== 'undefined' && document.body) {
    return document.body;
  }
  return null;
}

export function createModalScrollLockManager() {
  const activeLocks = new WeakMap<object, LockEntry>();

  const acquire = (target?: ScrollLockTargetLike | HTMLElement | null): (() => void) => {
    const resolvedTarget =
      (target as ScrollLockTargetLike | null) ??
      (typeof document !== 'undefined' && document.body
        ? (document.body as unknown as ScrollLockTargetLike)
        : null);
    if (!resolvedTarget) {
      return () => {};
    }

    const existing = activeLocks.get(resolvedTarget);
    if (existing) {
      existing.count += 1;
      let released = false;
      return () => {
        if (released) {
          return;
        }
        released = true;
        releaseTarget(resolvedTarget);
      };
    }

    const ownerDoc =
      resolvedTarget.ownerDocument ??
      (typeof document !== 'undefined'
        ? (document as unknown as ScrollLockTargetLike['ownerDocument'])
        : null);
    const docEl = ownerDoc?.documentElement ?? null;
    const win =
      ownerDoc?.defaultView ??
      (typeof window !== 'undefined'
        ? (window as unknown as NonNullable<NonNullable<ScrollLockTargetLike['ownerDocument']>['defaultView']>)
        : null);
    const isBodyTarget = Boolean(ownerDoc?.body && resolvedTarget === ownerDoc.body);

    const prevOverflow = resolvedTarget.style.overflow ?? '';
    const prevOverflowY = resolvedTarget.style.overflowY ?? '';
    const prevPaddingRight = resolvedTarget.style.paddingRight ?? '';
    const prevScrollbarComp = docEl?.style?.getPropertyValue?.('--hg-scrollbar-comp') ?? '';

    const targetComputed = win?.getComputedStyle?.(resolvedTarget);
    const computedPadStr = targetComputed?.paddingRight;
    const basePaddingPx = parsePaddingPx(prevPaddingRight || computedPadStr);
    const docGutter = isBodyTarget && docEl ? win?.getComputedStyle?.(docEl)?.scrollbarGutter : undefined;
    const targetGutter = targetComputed?.scrollbarGutter;
    const stableGutter =
      hasStableScrollbarGutter(docGutter) || hasStableScrollbarGutter(targetGutter);

    const beforeClientWidth = resolvedTarget.clientWidth;

    if (isBodyTarget) {
      resolvedTarget.style.overflow = 'hidden';
    } else {
      resolvedTarget.style.overflowY = 'hidden';
    }

    const afterClientWidth = resolvedTarget.clientWidth;
    let comp: ScrollbarCompensationResult;
    if (stableGutter) {
      comp = { scrollbarWidth: 0, nextPaddingRightPx: basePaddingPx };
    } else if (
      Number.isFinite(beforeClientWidth) &&
      Number.isFinite(afterClientWidth) &&
      afterClientWidth !== beforeClientWidth
    ) {
      const delta = Math.max(0, Math.round(afterClientWidth - beforeClientWidth));
      comp = { scrollbarWidth: delta, nextPaddingRightPx: basePaddingPx + delta };
    } else if (typeof resolvedTarget.getBoundingClientRect === 'function') {
      // Live DOM node whose clientWidth did not change when overflow became hidden
      // (stable gutter, overlay scrollbar, or non-overflowing content).
      comp = { scrollbarWidth: 0, nextPaddingRightPx: basePaddingPx };
    } else {
      // Non-DOM static unit-test mock object fallback
      comp = isBodyTarget
        ? computeScrollbarCompensation(
            win?.innerWidth ?? docEl?.clientWidth ?? 0,
            docEl?.clientWidth ?? win?.innerWidth ?? 0,
            basePaddingPx,
          )
        : computeScrollbarCompensation(
            typeof resolvedTarget.offsetWidth === 'number'
              ? resolvedTarget.offsetWidth
              : beforeClientWidth,
            beforeClientWidth,
            basePaddingPx,
          );
    }

    activeLocks.set(resolvedTarget, {
      count: 1,
      prevOverflow,
      prevOverflowY,
      prevPaddingRight,
      prevScrollbarComp,
      scrollbarWidth: comp.scrollbarWidth,
    });

    if (comp.scrollbarWidth > 0) {
      resolvedTarget.style.paddingRight = `${comp.nextPaddingRightPx}px`;
      if (isBodyTarget) {
        docEl?.style?.setProperty?.('--hg-scrollbar-comp', `${comp.scrollbarWidth}px`);
      }
    }

    let released = false;
    return () => {
      if (released) {
        return;
      }
      released = true;
      releaseTarget(resolvedTarget);
    };
  };

  const releaseTarget = (resolvedTarget: ScrollLockTargetLike) => {
    const entry = activeLocks.get(resolvedTarget);
    if (!entry) {
      return;
    }
    entry.count -= 1;
    if (entry.count > 0) {
      return;
    }
    activeLocks.delete(resolvedTarget);

    const ownerDoc =
      resolvedTarget.ownerDocument ??
      (typeof document !== 'undefined'
        ? (document as unknown as ScrollLockTargetLike['ownerDocument'])
        : null);
    const docEl = ownerDoc?.documentElement ?? null;
    const isBodyTarget = Boolean(ownerDoc?.body && resolvedTarget === ownerDoc.body);

    if (isBodyTarget) {
      resolvedTarget.style.overflow = entry.prevOverflow;
      resolvedTarget.style.paddingRight = entry.prevPaddingRight;
      if (entry.prevScrollbarComp) {
        docEl?.style?.setProperty?.('--hg-scrollbar-comp', entry.prevScrollbarComp);
      } else {
        docEl?.style?.removeProperty?.('--hg-scrollbar-comp');
      }
    } else {
      resolvedTarget.style.overflowY = entry.prevOverflowY;
      resolvedTarget.style.paddingRight = entry.prevPaddingRight;
    }
  };

  return { acquire };
}

const defaultScrollLockManager = createModalScrollLockManager();

/**
 * Ref-counted, scrollbar-width-compensated scroll lock to prevent horizontal jitter
 * when opening single or nested modals.
 */
export function acquireModalScrollLock(
  target?: ScrollLockTargetLike | HTMLElement | null,
): () => void {
  return defaultScrollLockManager.acquire(target);
}
