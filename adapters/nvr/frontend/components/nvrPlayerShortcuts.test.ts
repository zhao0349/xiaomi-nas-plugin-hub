import assert from 'node:assert/strict';
import test from 'node:test';

test('NVR fullscreen window shortcut helper handles Shadow DOM retargeting, composing, and key repeat', async () => {
  const { hasMatchingElementInPath, resolveNvrFullscreenWindowShortcut } = await import(
    './NvrPlayerControls'
  );
  const makeNode = (tokens: string[]) => ({
    matches: (selector: string) =>
      selector
        .split(',')
        .map((part) => part.trim())
        .some((part) => {
          if (part === 'button:not(.nvr-fs-backdrop)') {
            return tokens.includes('button') && !tokens.includes('.nvr-fs-backdrop');
          }
          return tokens.includes(part);
        }),
  });
  const shadowHost = {
    matches: () => false,
    closest: () => null,
  } as unknown as EventTarget;

  // Retargeted input / contenteditable inside Shadow DOM ignored even when controls are hidden
  const inputEvent = {
    key: ' ',
    target: shadowHost,
    composedPath: () => [makeNode(['input']) as unknown as EventTarget, shadowHost],
  };
  assert.equal(hasMatchingElementInPath(inputEvent, 'input'), true);
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(inputEvent, { shown: false, hasScrubber: true, muteDisabled: false }),
    { kind: 'ignore' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      {
        key: 'm',
        target: shadowHost,
        composedPath: () => [makeNode(['[contenteditable="true"]']) as unknown as EventTarget, shadowHost],
      },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'ignore' },
  );

  // Internal interactive controls exempted while controls are shown
  for (const token of ['.nvr-fs-center-btn', '.nvr-player-bar', '.nvr-speed-menu']) {
    const tokens = token === '.nvr-fs-center-btn' ? ['button', token] : [token];
    assert.deepEqual(
      resolveNvrFullscreenWindowShortcut(
        {
          key: ' ',
          target: shadowHost,
          composedPath: () => [makeNode(tokens) as unknown as EventTarget, shadowHost],
        },
        { shown: true, hasScrubber: true, muteDisabled: false },
      ),
      { kind: 'ignore' },
    );
  }

  // Backdrop inside Shadow DOM is excluded from button exemption and handles shortcuts
  const backdropPath = () => [makeNode(['button', '.nvr-fs-backdrop']) as unknown as EventTarget, shadowHost];
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: ' ', target: shadowHost, composedPath: backdropPath },
      { shown: true, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'toggle-play' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'm', target: shadowHost, composedPath: backdropPath },
      { shown: true, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'toggle-mute' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'ArrowLeft', target: shadowHost, composedPath: backdropPath },
      { shown: true, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'seek-delta', deltaSec: -5 },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'ArrowRight', target: shadowHost, composedPath: backdropPath },
      { shown: true, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'seek-delta', deltaSec: 5 },
  );

  // Composing events ignored; repeat suppressed on Space/M but allowed on arrows
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: ' ', isComposing: true, target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'ignore' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: ' ', repeat: true, target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'consume-repeat' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'M', repeat: true, target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'consume-repeat' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'ArrowRight', repeat: true, target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'seek-delta', deltaSec: 5 },
  );

  // Modifier keys and arrow keys without valid scrubber duration are ignored
  for (const mod of [{ altKey: true }, { ctrlKey: true }, { metaKey: true }]) {
    assert.deepEqual(
      resolveNvrFullscreenWindowShortcut(
        { key: 'ArrowLeft', ...mod, target: shadowHost, composedPath: backdropPath },
        { shown: false, hasScrubber: true, muteDisabled: false },
      ),
      { kind: 'ignore' },
    );
  }
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'ArrowLeft', target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: false, muteDisabled: false },
    ),
    { kind: 'ignore' },
  );
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: 'ArrowRight', target: shadowHost, composedPath: backdropPath },
      { shown: false, hasScrubber: false, muteDisabled: false },
    ),
    { kind: 'ignore' },
  );

  // Fallback when composedPath is absent uses target.closest(...)
  const lightInputTarget = {
    closest: (selector: string) => (selector.includes('input') ? {} : null),
  } as unknown as EventTarget;
  assert.equal(hasMatchingElementInPath({ target: lightInputTarget }, 'input'), true);
  assert.deepEqual(
    resolveNvrFullscreenWindowShortcut(
      { key: ' ', target: lightInputTarget },
      { shown: false, hasScrubber: true, muteDisabled: false },
    ),
    { kind: 'ignore' },
  );
});

test('NVR_NOTIFICATION_STAGES uses localized Chinese labels rather than raw English keys', async () => {
  const { NVR_NOTIFICATION_STAGES } = await import('../lib/nvrState');
  const rawEnglish = new Set(['preparing', 'exporting', 'dispatched', 'scanning', 'completed', 'failed', 'running', 'queued']);
  const stageValues = Object.values(NVR_NOTIFICATION_STAGES);
  assert.ok(stageValues.length >= 6);
  for (const label of stageValues) {
    assert.ok(label.trim().length > 0);
    assert.equal(rawEnglish.has(label.toLowerCase()), false, `Unexpected raw English stage: ${label}`);
    assert.match(label, /[\u4e00-\u9fff]/, `Expected Chinese stage label, got: ${label}`);
  }
});
