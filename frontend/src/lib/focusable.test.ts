import test from 'node:test';
import assert from 'node:assert/strict';
import { getVisibleFocusableElements, isElementVisibleAndFocusable } from './focusable';

interface FakeElementOptions {
  tagName?: string;
  type?: string;
  tabIndex?: number;
  disabled?: boolean;
  hidden?: boolean;
  inert?: boolean;
  display?: string;
  visibility?: string;
  computedDisplay?: string;
  computedVisibility?: string;
  isConnected?: boolean;
  closedDetails?: boolean;
  rectCount?: number;
  parentElement?: FakeElement | null;
}

class FakeElement {
  tagName: string;
  type: string;
  tabIndex: number;
  disabled: boolean;
  hidden: boolean;
  inert: boolean;
  isConnected: boolean;
  style: { display: string; visibility: string };
  parentElement: FakeElement | null;
  private closedDetails: boolean;
  private rectCount: number;
  private computedDisplay: string;
  private computedVisibility: string;
  childrenList: FakeElement[] = [];

  constructor(opts: FakeElementOptions = {}) {
    this.tagName = (opts.tagName ?? 'BUTTON').toUpperCase();
    this.type = opts.type ?? '';
    this.tabIndex = opts.tabIndex ?? 0;
    this.disabled = opts.disabled ?? false;
    this.hidden = opts.hidden ?? false;
    this.inert = opts.inert ?? false;
    this.isConnected = opts.isConnected ?? true;
    this.style = {
      display: opts.display ?? '',
      visibility: opts.visibility ?? '',
    };
    this.computedDisplay = opts.computedDisplay ?? opts.display ?? 'block';
    this.computedVisibility = opts.computedVisibility ?? opts.visibility ?? 'visible';
    this.closedDetails = opts.closedDetails ?? false;
    this.rectCount = opts.rectCount ?? 0;
    this.parentElement = opts.parentElement ?? null;
  }

  hasAttribute(name: string): boolean {
    if (name === 'hidden') return this.hidden;
    if (name === 'inert') return this.inert;
    return false;
  }

  matches(selector: string): boolean {
    if (selector === ':disabled') return this.disabled;
    return false;
  }

  closest(selector: string): FakeElement | null {
    if (selector === 'details:not([open]) > :not(summary)' && this.closedDetails) {
      return this;
    }
    return null;
  }

  getClientRects(): { length: number } {
    return { length: this.rectCount };
  }

  querySelectorAll(): FakeElement[] {
    return this.childrenList;
  }

  get ownerDocument() {
    return {
      defaultView: {
        getComputedStyle: (el: FakeElement) => ({
          display: el.computedDisplay,
          visibility: el.computedVisibility,
        }),
      },
    };
  }
}

test('getVisibleFocusableElements filters hidden, inert, display:none, visibility:hidden, input[type=hidden], disabled, closed details, and disconnected nodes', () => {
  const container = new FakeElement({ tagName: 'DIV', rectCount: 0 });
  const hiddenParent = new FakeElement({ tagName: 'DIV', hidden: true, parentElement: container });
  const inertParent = new FakeElement({ tagName: 'DIV', inert: true, parentElement: container });
  const displayNoneParent = new FakeElement({
    tagName: 'DIV',
    computedDisplay: 'none',
    parentElement: container,
  });

  const visibleBtn = new FakeElement({ tagName: 'BUTTON', parentElement: container });
  const hiddenAttrBtn = new FakeElement({ tagName: 'BUTTON', hidden: true, parentElement: container });
  const hiddenAncestorBtn = new FakeElement({ tagName: 'BUTTON', parentElement: hiddenParent });
  const inertBtn = new FakeElement({ tagName: 'BUTTON', inert: true, parentElement: container });
  const inertAncestorBtn = new FakeElement({ tagName: 'BUTTON', parentElement: inertParent });
  const hiddenInput = new FakeElement({ tagName: 'INPUT', type: 'hidden', parentElement: container });
  const displayNoneBtn = new FakeElement({
    tagName: 'BUTTON',
    computedDisplay: 'none',
    parentElement: container,
  });
  const displayNoneAncestorBtn = new FakeElement({
    tagName: 'BUTTON',
    parentElement: displayNoneParent,
  });
  const visibilityHiddenBtn = new FakeElement({
    tagName: 'BUTTON',
    computedVisibility: 'hidden',
    parentElement: container,
  });
  const disabledBtn = new FakeElement({ tagName: 'BUTTON', disabled: true, parentElement: container });
  const negativeTabIndexBtn = new FakeElement({
    tagName: 'BUTTON',
    tabIndex: -1,
    parentElement: container,
  });
  const closedDetailsBtn = new FakeElement({
    tagName: 'BUTTON',
    closedDetails: true,
    parentElement: container,
  });
  const disconnectedBtn = new FakeElement({
    tagName: 'BUTTON',
    isConnected: false,
    parentElement: container,
  });

  container.childrenList = [
    visibleBtn,
    hiddenAttrBtn,
    hiddenAncestorBtn,
    inertBtn,
    inertAncestorBtn,
    hiddenInput,
    displayNoneBtn,
    displayNoneAncestorBtn,
    visibilityHiddenBtn,
    disabledBtn,
    negativeTabIndexBtn,
    closedDetailsBtn,
    disconnectedBtn,
  ];

  // Zero-geometry environment (e.g. JSDOM): visibleBtn is still returned.
  const result = getVisibleFocusableElements(container as unknown as HTMLElement);
  assert.deepEqual(result, [visibleBtn as unknown as HTMLElement]);
});

test('getVisibleFocusableElements enforces layout geometry when container has non-zero client rects', () => {
  const container = new FakeElement({ tagName: 'DIV', rectCount: 1 });
  const visibleWithRect = new FakeElement({
    tagName: 'BUTTON',
    rectCount: 1,
    parentElement: container,
  });
  const collapsedWithoutRect = new FakeElement({
    tagName: 'BUTTON',
    rectCount: 0,
    parentElement: container,
  });
  container.childrenList = [visibleWithRect, collapsedWithoutRect];

  const result = getVisibleFocusableElements(container as unknown as HTMLElement);
  assert.deepEqual(result, [visibleWithRect as unknown as HTMLElement]);
  assert.equal(isElementVisibleAndFocusable(collapsedWithoutRect as unknown as HTMLElement, true), false);
  assert.equal(isElementVisibleAndFocusable(collapsedWithoutRect as unknown as HTMLElement, false), true);
});
