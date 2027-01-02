import React, { useEffect, useRef } from 'react';
import { HyperGlassIcon } from './HyperGlassIcon';
import { getVisibleFocusableElements } from '../lib/focusable';
import { trapModalTabKey, type ModalStackEntry } from '../lib/modalStack';
import { acquireModalScrollLock, resolveScrollLockTarget } from '../lib/modalScrollLock';
import {
  isEventPopoverDismiss,
  isTransientModalLayerTop,
  registerTransientModalLayer,
} from './useModalKeyboardFocus';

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
  const armedBackdropEntryIdRef = useRef<string | null>(null);
  const hasOpenModal = stack.length > 0;

  useEffect(() => {
    armedBackdropEntryIdRef.current = null;
  }, [topModalId]);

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
    const focusables = getVisibleFocusableElements(dialogNode);
    if (focusables.length > 0) {
      // Focus the primary cancel or close button initially for safe keyboard operation
      const preferred =
        focusables.find(el => el.dataset.autofocus === 'true') ??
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
        trapModalTabKey(topDialogRef.current, event);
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
            onPointerDownCapture={() => {
              armedBackdropEntryIdRef.current = null;
            }}
            onPointerDown={(event) => {
              if (
                event.target === event.currentTarget &&
                isTop &&
                !busy &&
                !isEventPopoverDismiss(event.nativeEvent) &&
                isTransientModalLayerTop(`modal-stack:${entry.id}`)
              ) {
                armedBackdropEntryIdRef.current = entry.id;
              }
            }}
            onPointerCancel={() => {
              armedBackdropEntryIdRef.current = null;
            }}
            onClick={(event) => {
              const wasArmed = armedBackdropEntryIdRef.current === entry.id;
              armedBackdropEntryIdRef.current = null;
              if (
                wasArmed &&
                event.target === event.currentTarget &&
                isTop &&
                !busy &&
                isTransientModalLayerTop(`modal-stack:${entry.id}`)
              ) {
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
