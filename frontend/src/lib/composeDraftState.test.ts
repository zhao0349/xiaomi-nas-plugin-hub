import test from 'node:test';
import assert from 'node:assert/strict';

import {
  addComposeDraftEnvRow,
  applyComposeEnvRevealUpdate,
  buildComposeEnvPayload,
  createComposeDraftFromDetail,
  createEmptyComposeDraft,
  isComposeDraftDirty,
  markComposeDraftSaved,
  removeComposeDraftEnvRow,
  resolveComposeStackLifecycleControls,
  updateComposeDraftEnvRow,
  updateComposeDraftStackName,
  updateComposeDraftYaml,
} from './composeDraftState';
import type { DockerComposeStackDetail } from './pluginWorkbenches';

const SYNTHETIC_STACK_A_DETAIL: DockerComposeStackDetail = {
  stack: {
    name: 'stack-a',
    updatedAt: 1730000000,
    pendingUpdate: true,
    status: 'running',
    serviceCount: 1,
    runningCount: 1,
    totalCount: 1,
    hasEnv: true,
    envCount: 2,
  },
  yaml: 'services:\n  web:\n    image: nginx:1.25\n    ports:\n      - "${PORT}:80"\n',
  hasSourceYaml: true,
  pendingUpdate: true,
  candidateYaml: 'services:\n  web:\n    image: nginx:1.26-candidate\n    ports:\n      - "${PORT}:80"\n',
  env: [
    { key: 'PORT', value: '8080', secret: false, masked: false },
    { key: 'API_TOKEN', value: '', secret: true, masked: true },
  ],
};

const SYNTHETIC_STACK_A_REVEALED_ENV = [
  { key: 'PORT', value: '8080', secret: false, masked: false },
  { key: 'API_TOKEN', value: 'synthetic-token-value', secret: true, masked: false },
];

test('toggling secret reveal on stack A updates only unedited rows and preserves edited YAML and PORT draft', () => {
  let seq = 0;
  const nextId = () => `env-${++seq}`;

  let draft = createComposeDraftFromDetail(SYNTHETIC_STACK_A_DETAIL, false, nextId);
  assert.equal(isComposeDraftDirty(draft), false);
  assert.equal(draft.selectedStack, 'stack-a');
  assert.equal(draft.stackName, 'stack-a');
  assert.equal(draft.pendingCandidate, SYNTHETIC_STACK_A_DETAIL.candidateYaml);

  // User edits stack A's YAML and normal PORT env row
  const editedYaml = 'services:\n  web:\n    image: nginx:1.27\n    ports:\n      - "${PORT}:80"\n';
  draft = updateComposeDraftYaml(draft, editedYaml);
  const portRow = draft.envRows.find((r) => r.key === 'PORT');
  assert.ok(portRow);
  draft = updateComposeDraftEnvRow(draft, portRow.id, 'value', '9090');
  draft = addComposeDraftEnvRow(draft, nextId());
  const addedRow = draft.envRows[draft.envRows.length - 1];
  draft = updateComposeDraftEnvRow(draft, addedRow.id, 'key', 'EXTRA_PORT');
  draft = updateComposeDraftEnvRow(draft, addedRow.id, 'value', '9091');

  assert.equal(isComposeDraftDirty(draft), true);

  // Toggle reveal ON: server returns old saved YAML + old PORT=8080 + plaintext API_TOKEN
  const revealed = applyComposeEnvRevealUpdate(draft, SYNTHETIC_STACK_A_REVEALED_ENV, true);
  assert.equal(revealed.envRevealed, true);
  assert.equal(revealed.yaml, editedYaml, 'edited YAML must be preserved on reveal');
  assert.equal(revealed.stackName, 'stack-a');
  assert.equal(revealed.pendingCandidate, SYNTHETIC_STACK_A_DETAIL.candidateYaml);

  const revealedPort = revealed.envRows.find((r) => r.key === 'PORT');
  const revealedToken = revealed.envRows.find((r) => r.key === 'API_TOKEN');
  const revealedExtra = revealed.envRows.find((r) => r.key === 'EXTRA_PORT');
  assert.equal(revealedPort?.value, '9090', 'edited PORT must not be overwritten by saved value 8080');
  assert.equal(revealedPort?.dirty, true);
  assert.equal(revealedToken?.value, 'synthetic-token-value', 'unedited secret row must be revealed');
  assert.equal(revealedToken?.masked, false);
  assert.equal(revealedToken?.dirty, false);
  assert.equal(revealedExtra?.value, '9091', 'newly added env row must be preserved');

  // Toggle reveal OFF: unedited secret re-masks, edited PORT and YAML stay intact
  const hidden = applyComposeEnvRevealUpdate(revealed, null, false);
  assert.equal(hidden.envRevealed, false);
  assert.equal(hidden.yaml, editedYaml);
  assert.equal(hidden.envRows.find((r) => r.key === 'PORT')?.value, '9090');
  assert.equal(hidden.envRows.find((r) => r.key === 'EXTRA_PORT')?.value, '9091');
  const hiddenToken = hidden.envRows.find((r) => r.key === 'API_TOKEN');
  assert.equal(hiddenToken?.value, '');
  assert.equal(hiddenToken?.masked, true);
  assert.equal(hiddenToken?.keepExisting, true);
  assert.equal(isComposeDraftDirty(hidden), true);

  // Clean stack toggling reveal does not falsely mark draft dirty
  const cleanA = createComposeDraftFromDetail(SYNTHETIC_STACK_A_DETAIL, false, nextId);
  const cleanRevealed = applyComposeEnvRevealUpdate(cleanA, SYNTHETIC_STACK_A_REVEALED_ENV, true);
  assert.equal(isComposeDraftDirty(cleanRevealed), false);
  const cleanHidden = applyComposeEnvRevealUpdate(cleanRevealed, null, false);
  assert.equal(isComposeDraftDirty(cleanHidden), false);
});

test('switching from stack A to unmanaged stack B (404) requires dirty handling and initializes clean empty draft for B', () => {
  let seq = 0;
  const nextId = () => `env-${++seq}`;

  // 1. Load stack A with YAML, PORT=8080, and pendingCandidate
  let draftA = createComposeDraftFromDetail(SYNTHETIC_STACK_A_DETAIL, false, nextId);
  const portRow = draftA.envRows.find((r) => r.key === 'PORT');
  assert.ok(portRow);
  draftA = updateComposeDraftEnvRow(draftA, portRow.id, 'value', '8081');

  // Unsaved edits on A must be detected before switching target to B
  assert.equal(isComposeDraftDirty(draftA), true);

  // 2. After user confirms discarding A's draft and B returns 404 COMPOSE_STACK_NOT_FOUND,
  // initialize an independent empty draft for stack B
  let draftB = createEmptyComposeDraft('stack-b');
  assert.equal(draftB.selectedStack, null);
  assert.equal(draftB.stackName, 'stack-b');
  assert.equal(draftB.yaml, '', 'stack B must not inherit stack A YAML');
  assert.deepEqual(draftB.envRows, [], 'stack B must not inherit stack A PORT/env');
  assert.equal(draftB.pendingCandidate, null, 'stack B must not inherit stack A candidate YAML');
  assert.equal(draftB.envRevealed, false);
  assert.equal(isComposeDraftDirty(draftB), false);

  // Empty YAML blocks submission until user enters stack B YAML
  assert.equal(Boolean(draftB.yaml.trim()), false);

  // 3. User enters stack B's own YAML and PORT=8082
  const stackBYaml = 'services:\n  app:\n    image: nginx:alpine\n    ports:\n      - "${PORT}:80"\n';
  draftB = updateComposeDraftYaml(draftB, stackBYaml);
  draftB = addComposeDraftEnvRow(draftB, nextId());
  const bRow = draftB.envRows[0];
  draftB = updateComposeDraftEnvRow(draftB, bRow.id, 'key', 'PORT');
  draftB = updateComposeDraftEnvRow(draftB, bRow.id, 'value', '8082');

  assert.equal(isComposeDraftDirty(draftB), true);
  assert.equal(Boolean(draftB.yaml.trim()), true);
  assert.deepEqual(buildComposeEnvPayload(draftB.envRows), [{ key: 'PORT', value: '8082' }]);

  // 4. After successful deploy of B, draft becomes clean baseline for stack-b
  const savedB = markComposeDraftSaved(draftB, 'stack-b');
  assert.equal(savedB.selectedStack, 'stack-b');
  assert.equal(savedB.stackName, 'stack-b');
  assert.equal(isComposeDraftDirty(savedB), false);

  // Removing a row or changing stack name marks draft dirty again
  assert.equal(isComposeDraftDirty(removeComposeDraftEnvRow(savedB, savedB.envRows[0].id)), true);
  assert.equal(isComposeDraftDirty(updateComposeDraftStackName(savedB, 'stack-c')), true);
});

test('config-retained empty stacks expose redeploy instead of invalid start action', () => {
  // After compose down (removeConfig: false), stack is empty (0/0 containers)
  const emptyControls = resolveComposeStackLifecycleControls({
    status: 'empty',
    runningCount: 0,
    totalCount: 0,
  });
  assert.deepEqual(emptyControls, {
    isEmptyStack: true,
    primaryAction: 'redeploy',
    canStart: false,
    canStop: false,
    canRestart: false,
    canRedeploy: true,
  });

  // Stopped stack with existing containers can start and restart
  const stoppedControls = resolveComposeStackLifecycleControls({
    status: 'stopped',
    runningCount: 0,
    totalCount: 2,
  });
  assert.deepEqual(stoppedControls, {
    isEmptyStack: false,
    primaryAction: 'start',
    canStart: true,
    canStop: false,
    canRestart: true,
    canRedeploy: false,
  });

  // Partial stack can start remaining, stop running, or restart
  const partialControls = resolveComposeStackLifecycleControls({
    status: 'partial',
    runningCount: 1,
    totalCount: 2,
  });
  assert.deepEqual(partialControls, {
    isEmptyStack: false,
    primaryAction: 'start',
    canStart: true,
    canStop: true,
    canRestart: true,
    canRedeploy: false,
  });

  // Fully running stack disables start and allows stop/restart
  const runningControls = resolveComposeStackLifecycleControls({
    status: 'running',
    runningCount: 2,
    totalCount: 2,
  });
  assert.deepEqual(runningControls, {
    isEmptyStack: false,
    primaryAction: 'start',
    canStart: false,
    canStop: true,
    canRestart: true,
    canRedeploy: false,
  });
});
