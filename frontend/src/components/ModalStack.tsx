import React, { useEffect, useRef } from 'react';
import { HyperGlassIcon } from './HyperGlassIcon';
import { cycleFocusIndex, type ModalStackEntry } from '../lib/modalStack';
import { acquireModalScrollLock, resolveScrollLockTarget } from '../lib/modalScrollLock';
import { isTransientModalLayerTop, registerTransientModalLayer } from './useModalKeyboardFocus';

/**
 * Resolves the element ID to restore focus to when a modal layer is popped.
 * Prefers an explicit override, falling back to the popped top entry's `triggerElementId`.
 */
export function resolvePoppedTriggerId<TPayload = unknown>(
  prevStack: ReadonlyArray<ModalStackEntry<TPayload>>,
  nextStack: ReadonlyArray<ModalStackEntry<TPayload>>,
  explicitTriggerId: string | null | undefined,
): string | null {
  if (nextStack.length >= prevStack.length) {
    return null;
  }
  if (typeof explicitTriggerId === 'string' && explicitTriggerId.trim()) {
    return explicitTriggerId;
  }
  return prevStack[prevStack.length - 1]?.triggerElementId ?? null;
}

/**
 * Focuses an element with `{ preventScroll: true }` and never falls back to parameterless `focus()`,
 * avoiding abrupt jump scrolls that override smooth scroll positioning.
 */
export function focusElementWithoutScroll(
  el: { focus?: (options?: FocusOptions) => void } | null | undefined,
): boolean {
  if (!el || typeof el.focus !== 'function') {
    return false;
  }
  try {
    el.focus({ preventScroll: true });
    return true;
  } catch {
    return false;
  }
}

export interface ModalRenderProps<TPayload = unknown> {
  entry: ModalStackEntry<TPayload>;
  isTop: boolean;
  onRequestClose: () => void;
}

export interface ModalStackHostProps<TPayload = unknown> {
  stack: ReadonlyArray<ModalStackEntry<TPayload>>;
  lastRestoredTriggerId: string | null;
  onPopTop: () => void;
  renderBody: (props: ModalRenderProps<TPayload>) => React.ReactNode;
  renderFooter: (props: ModalRenderProps<TPayload>) => React.ReactNode;
  busy?: boolean;
}

const FOCUSABLE_SELECTOR =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function ModalStackHost<TPayload = unknown>({
  stack,
  lastRestoredTriggerId,
  onPopTop,
  renderBody,
  renderFooter,
  busy = false,
}: ModalStackHostProps<TPayload>): React.ReactElement | null {
  const stackRootRef = useRef<HTMLDivElement | null>(null);
  const rootNodeRef = useRef<
    (Document & { getElementById?: (id: string) => HTMLElement | null })
    | (ShadowRoot & { getElementById?: (id: string) => HTMLElement | null })
    | null
  >(null);
  const topDialogRef = useRef<HTMLDivElement | null>(null);
  const prevStackRef = useRef<ReadonlyArray<ModalStackEntry<TPayload>>>(stack);
  const latestStackRef = useRef<ReadonlyArray<ModalStackEntry<TPayload>>>(stack);
  latestStackRef.current = stack;
  const stackKey = stack.map((entry) => `${entry.id}:${entry.triggerElementId ?? ''}`).join('|');
  const busyRef = useRef<boolean>(busy);
  busyRef.current = busy;
  const onPopTopRef = useRef(onPopTop);
  onPopTopRef.current = onPopTop;
  const topModalId = stack.length > 0 ? stack[stack.length - 1].id : null;
  const topModalIdRef = useRef<string | null>(topModalId);
  topModalIdRef.current = topModalId;
  const hasOpenModal = stack.length > 0;

  useEffect(() => {
    if (!topModalId) {
      return undefined;
    }
    return registerTransientModalLayer(`modal-stack:${topModalId}`);
  }, [topModalId]);

  // Capture owning Document or ShadowRoot while mounted so focus restoration still finds trigger inside ShadowRoot after stack empties
  useEffect(() => {
    if (stack.length > 0) {
      const node = (stackRootRef.current?.getRootNode?.() ??
        topDialogRef.current?.getRootNode?.()) as
        | (Document & { getElementById?: (id: string) => HTMLElement | null })
        | (ShadowRoot & { getElementById?: (id: string) => HTMLElement | null })
        | undefined;
      if (node) {
        rootNodeRef.current = node;
      }
    }
  }, [stack.length]);

  // Restore focus to the trigger control when a modal layer is popped without triggering jump scrolling
  useEffect(() => {
    const currentStack = latestStackRef.current;
    const targetTriggerId = resolvePoppedTriggerId(
      prevStackRef.current,
      currentStack,
      lastRestoredTriggerId,
    );
    if (targetTriggerId) {
      const rootNode = rootNodeRef.current;
      const triggerEl =
        rootNode?.getElementById?.(targetTriggerId) ??
        (typeof document !== 'undefined' ? document.getElementById(targetTriggerId) : null);
      focusElementWithoutScroll(triggerEl);
    }
    prevStackRef.current = currentStack;
  }, [stackKey, lastRestoredTriggerId]);

  // Lock background scroll while any modal is open (scrollbar-width compensated)
  useEffect(() => {
    if (!hasOpenModal || typeof document === 'undefined') {
      return undefined;
    }
    const target = resolveScrollLockTarget(stackRootRef.current);
    return acquireModalScrollLock(target);
  }, [hasOpenModal]);

  // Focus first focusable element inside the newly opened top modal (decoupled from busy toggles)
  useEffect(() => {
    if (!topModalId) {
      return;
    }
    const dialogNode = topDialogRef.current;
    if (!dialogNode) {
      return;
    }
    const currentRoot = dialogNode.getRootNode?.() as
      | (Document | ShadowRoot)
      | undefined;
    const activeEl =
      ((currentRoot && 'activeElement' in currentRoot ? currentRoot.activeElement : null) ??
        (typeof document !== 'undefined' ? document.activeElement : null)) as Node | null;
    if (activeEl && dialogNode.contains(activeEl)) {
      return;
    }
    const focusables = Array.from(
      dialogNode.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
    );
    if (focusables.length > 0) {
      // Focus the primary cancel or close button initially for safe keyboard operation
      const preferred =
        dialogNode.querySelector<HTMLElement>('[data-autofocus="true"]') ??
        focusables[0];
      focusElementWithoutScroll(preferred);
    } else {
      focusElementWithoutScroll(dialogNode);
    }
  }, [topModalId]);

  // Trap Escape and Tab while at least one modal is open
  useEffect(() => {
    if (!hasOpenModal) {
      return;
    }

    const handleKeyDown = (event: KeyboardEvent) => {
      const activeId = topModalIdRef.current;
      if (!activeId || !isTransientModalLayerTop(`modal-stack:${activeId}`)) {
        return;
      }

      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        if (!busyRef.current) {
          onPopTopRef.current();
        }
        return;
      }

      if (event.key === 'Tab' && topDialogRef.current) {
        const focusables = Array.from(
          topDialogRef.current.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR),
        );
        if (focusables.length === 0) {
          event.preventDefault();
          return;
        }
        const currentRoot = topDialogRef.current.getRootNode?.() as
          | (Document | ShadowRoot)
          | undefined;
        const activeEl =
          ((currentRoot && 'activeElement' in currentRoot ? currentRoot.activeElement : null) ??
            (typeof document !== 'undefined' ? document.activeElement : null)) as HTMLElement | null;
        const currentIndex = activeEl ? focusables.indexOf(activeEl) : -1;
        const nextIndex = cycleFocusIndex(
          currentIndex,
          focusables.length,
          event.shiftKey,
        );
        if (nextIndex >= 0) {
          event.preventDefault();
          focusables[nextIndex].focus();
        }
      }
    };

    window.addEventListener('keydown', handleKeyDown, true);
    return () => window.removeEventListener('keydown', handleKeyDown, true);
  }, [hasOpenModal]);

  if (stack.length === 0) {
    return null;
  }

  return (
    <div ref={stackRootRef} className="hg-modal-stack-root">
      {stack.map((entry, index) => {
        const isTop = index === stack.length - 1;
        const titleId = `hg-modal-title-${entry.id}`;
        return (
          <div
            key={entry.id}
            className={`hg-modal-backdrop${isTop ? ' is-top' : ' is-underlay'}`}
            onMouseDown={(event) => {
              if (event.target === event.currentTarget && isTop && !busy) {
                onPopTop();
              }
            }}
          >
            <div
              ref={isTop ? topDialogRef : undefined}
              role="dialog"
              aria-modal={isTop ? 'true' : undefined}
              aria-hidden={!isTop ? 'true' : undefined}
              aria-labelledby={titleId}
              tabIndex={-1}
              className="hg-modal-dialog"
            >
              {/* Zone 1: Fixed Header with single [✕] close button */}
              <header className="hg-modal-header">
                <h2 id={titleId} className="hg-modal-title">
                  {entry.title}
                </h2>
                <button
                  type="button"
                  className="hg-btn hg-btn-ghost hg-modal-close-btn"
                  aria-label="关闭弹窗"
                  disabled={busy}
                  onClick={() => {
                    if (isTop && !busy) {
                      onPopTop();
                    }
                  }}
                >
                  <HyperGlassIcon name="close" size={18} />
                </button>
              </header>

              {/* Zone 2: Scrollable Content Body with scroll shadow cues */}
              <div className="hg-modal-body">
                {renderBody({ entry, isTop, onRequestClose: onPopTop })}
              </div>

              {/* Zone 3: Fixed Footer with unified action bar */}
              <footer className="hg-modal-footer">
                {renderFooter({ entry, isTop, onRequestClose: onPopTop })}
              </footer>
            </div>
          </div>
        );
      })}
    </div>
  );
}
