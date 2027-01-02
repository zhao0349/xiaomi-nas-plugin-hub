import { formatClockDuration } from '../../../../frontend/src/lib/timeFormat';

export function isFocusVisibleTarget(target: EventTarget | null): boolean {
  const candidate = target as { matches?: (selector: string) => boolean } | null;
  if (!candidate || typeof candidate.matches !== 'function') {
    return false;
  }
  try {
    return candidate.matches(':focus-visible');
  } catch {
    return true;
  }
}

const EDITABLE_SHORTCUT_TARGET_SELECTOR =
  'input, textarea, select, [contenteditable="true"], [contenteditable=""], [contenteditable="plaintext-only"]';
const INTERACTIVE_SHORTCUT_CONTROL_SELECTOR =
  'button:not(.nvr-fs-backdrop), a, [role="slider"], [role="menuitemradio"], .nvr-player-bar, .nvr-speed-menu';

export interface NvrKeyboardEventLike {
  key: string;
  defaultPrevented?: boolean;
  isComposing?: boolean;
  repeat?: boolean;
  altKey?: boolean;
  ctrlKey?: boolean;
  metaKey?: boolean;
  target?: EventTarget | null;
  composedPath?: () => EventTarget[];
}

export type NvrFullscreenShortcutAction =
  | { kind: 'ignore' }
  | { kind: 'consume-repeat' }
  | { kind: 'toggle-play' }
  | { kind: 'seek-delta'; deltaSec: -5 | 5 }
  | { kind: 'toggle-mute' };

export function hasMatchingElementInPath(
  event: Pick<NvrKeyboardEventLike, 'target' | 'composedPath'>,
  selector: string,
): boolean {
  const path = typeof event.composedPath === 'function' ? event.composedPath() : [];
  if (path.length > 0) {
    return path.some((node) => {
      const candidate = node as { matches?: (sel: string) => boolean } | null;
      if (!candidate || typeof candidate.matches !== 'function') {
        return false;
      }
      try {
        return candidate.matches(selector);
      } catch {
        return false;
      }
    });
  }
  const target = event.target as { closest?: (sel: string) => unknown } | null;
  if (!target || typeof target.closest !== 'function') {
    return false;
  }
  try {
    return Boolean(target.closest(selector));
  } catch {
    return false;
  }
}

export function resolveNvrFullscreenWindowShortcut(
  event: NvrKeyboardEventLike,
  options: {
    shown: boolean;
    hasScrubber: boolean;
    muteDisabled: boolean;
  },
): NvrFullscreenShortcutAction {
  if (
    event.defaultPrevented ||
    event.isComposing ||
    event.altKey ||
    event.ctrlKey ||
    event.metaKey
  ) {
    return { kind: 'ignore' };
  }
  if (hasMatchingElementInPath(event, EDITABLE_SHORTCUT_TARGET_SELECTOR)) {
    return { kind: 'ignore' };
  }
  if (options.shown && hasMatchingElementInPath(event, INTERACTIVE_SHORTCUT_CONTROL_SELECTOR)) {
    return { kind: 'ignore' };
  }
  if (event.key === ' ') {
    return event.repeat ? { kind: 'consume-repeat' } : { kind: 'toggle-play' };
  }
  if (event.key === 'ArrowLeft' && options.hasScrubber) {
    return { kind: 'seek-delta', deltaSec: -5 };
  }
  if (event.key === 'ArrowRight' && options.hasScrubber) {
    return { kind: 'seek-delta', deltaSec: 5 };
  }
  if ((event.key === 'm' || event.key === 'M') && !options.muteDisabled) {
    return event.repeat ? { kind: 'consume-repeat' } : { kind: 'toggle-mute' };
  }
  return { kind: 'ignore' };
}

export const AUTO_HIDE_MS = 3000;
export const SPEED_HOVER_CLOSE_MS = 180;
export const SPEED_HOVER_CLICK_GUARD_MS = 350;

export const NVR_PLAYBACK_RATES = [0.5, 1, 2, 4] as const;

export function formatMediaClock(rawSeconds: number): string {
  return formatClockDuration(rawSeconds);
}
