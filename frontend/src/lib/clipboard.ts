interface ClipboardHostNavigator {
  clipboard?: { writeText?: (text: string) => Promise<void> } | null;
}

interface ClipboardHostDocument {
  activeElement?: unknown;
  body?: { appendChild: (node: unknown) => void; removeChild?: (node: unknown) => void } | null;
  createElement?: (tag: string) => Record<string, unknown>;
  execCommand?: (command: string) => boolean;
}

export interface CopyTextToClipboardOptions {
  focusAnchor?: { getRootNode?: () => unknown } | null;
  canFallback?: () => boolean;
  restoreFocusOnFailure?: boolean;
  navigator?: ClipboardHostNavigator;
  document?: ClipboardHostDocument;
}

/**
 * Copy text using Async Clipboard first, then a hidden readonly textarea element
 * with `document.execCommand('copy')` (matches repo fallback pattern for
 * untrusted HTTPS LAN certs and Electron/WebView hosts).
 * By default a failed fallback leaves focus to the caller for manual selection.
 * Callers that only show a notice can restore the focus held just before fallback.
 */
export async function copyTextToClipboard(
  text: string,
  options: CopyTextToClipboardOptions = {},
): Promise<boolean> {
  if (!text) return false;
  const nav = options.navigator ?? (typeof navigator !== 'undefined' ? (navigator as unknown as ClipboardHostNavigator) : undefined);
  let copied = false;
  try {
    if (nav?.clipboard && typeof nav.clipboard.writeText === 'function') {
      await nav.clipboard.writeText(text);
      copied = true;
    }
  } catch {
    copied = false;
  }
  if (copied) return true;
  if (options.canFallback && !options.canFallback()) return false;

  const doc = options.document ?? (typeof document !== 'undefined' ? (document as unknown as ClipboardHostDocument) : undefined);
  if (!doc?.body || typeof doc.body.appendChild !== 'function' || typeof doc.createElement !== 'function') {
    return false;
  }
  const rootNode = options.focusAnchor?.getRootNode?.() as { activeElement?: unknown } | null | undefined;
  const prevFocused = (
    (rootNode && 'activeElement' in rootNode ? rootNode.activeElement : null)
    ?? doc.activeElement
  ) as { isConnected?: boolean; focus?: (opts?: { preventScroll?: boolean }) => void } | null | undefined;
  const textarea = doc.createElement('textarea');
  textarea.value = text;
  if (typeof textarea.setAttribute === 'function') {
    (textarea.setAttribute as (name: string, value: string) => void)('readonly', '');
  }
  const styleObj = (textarea.style && typeof textarea.style === 'object')
    ? (textarea.style as Record<string, unknown>)
    : ({} as Record<string, unknown>);
  styleObj.position = 'fixed';
  styleObj.top = '-9999px';
  styleObj.left = '-9999px';
  styleObj.opacity = '0';
  if (!textarea.style || typeof textarea.style !== 'object') {
    textarea.style = styleObj;
  }
  try {
    doc.body.appendChild(textarea);
    if (typeof textarea.select === 'function') {
      (textarea.select as () => void)();
    }
    if (typeof textarea.setSelectionRange === 'function') {
      (textarea.setSelectionRange as (start: number, end: number) => void)(0, text.length);
    }
    copied = typeof doc.execCommand === 'function' && Boolean(doc.execCommand('copy'));
  } catch {
    copied = false;
  } finally {
    try {
      const parent = textarea.parentNode as { removeChild?: (node: unknown) => void } | null | undefined;
      if (parent && typeof parent.removeChild === 'function') {
        parent.removeChild(textarea);
      } else if (typeof doc.body.removeChild === 'function') {
        doc.body.removeChild(textarea);
      }
    } catch {
      // Ignore cleanup errors.
    }
    if ((copied || options.restoreFocusOnFailure) && prevFocused?.isConnected && typeof prevFocused.focus === 'function') {
      try {
        prevFocused.focus({ preventScroll: true });
      } catch {
        // Ignore focus restoration errors.
      }
    }
  }
  return copied;
}

interface RangeLike {
  selectNodeContents: (node: Node) => void;
}

interface SelectionLike {
  removeAllRanges: () => void;
  addRange: (range: Range) => void;
  toString?: () => string;
  setBaseAndExtent?: (anchorNode: Node, anchorOffset: number, focusNode: Node, focusOffset: number) => void;
}

interface SelectableNode {
  childNodes?: { length: number };
  ownerDocument?: { createRange?: () => RangeLike } | null;
  getRootNode?: () => { getSelection?: () => SelectionLike | null } | null;
}

export interface SelectElementTextOptions {
  window?: { getSelection?: () => SelectionLike | null };
  document?: { createRange?: () => RangeLike };
}

/**
 * Selects all text contents of a DOM element, preferring `ShadowRoot.getSelection()`
 * inside desktop micro-app Shadow DOM hosts before falling back to `window.getSelection()`.
 */
export function selectElementText(
  node: Node | SelectableNode | null | undefined,
  options: SelectElementTextOptions = {},
): boolean {
  if (!node) return false;
  try {
    const win = options.window ?? (typeof window !== 'undefined' ? (window as unknown as SelectElementTextOptions['window']) : undefined);
    const selectable = node as SelectableNode;
    const doc = selectable.ownerDocument
      ?? options.document
      ?? (typeof document !== 'undefined' ? (document as unknown as SelectElementTextOptions['document']) : undefined);
    const rootSelection = selectable.getRootNode?.()?.getSelection?.();
    const selection = rootSelection ?? win?.getSelection?.();
    if (!selection || !doc || typeof doc.createRange !== 'function') return false;
    const range = doc.createRange();
    range.selectNodeContents(node as Node);
    selection.removeAllRanges();
    selection.addRange(range as Range);
    if (
      typeof selection.toString === 'function'
      && !selection.toString()
      && typeof selection.setBaseAndExtent === 'function'
    ) {
      selection.setBaseAndExtent(node as Node, 0, node as Node, selectable.childNodes?.length ?? 0);
    }
    return true;
  } catch {
    return false;
  }
}
