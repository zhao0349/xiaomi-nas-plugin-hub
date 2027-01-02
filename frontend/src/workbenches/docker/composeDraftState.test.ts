import test from 'node:test';
import assert from 'node:assert/strict';

import {
  addComposeDraftEnvRow,
  applyComposeEnvRevealUpdate,
  buildComposeEnvPayload,
  createComposeDraftFromDetail,
  createComposeSubmittedDraftSnapshot,
  createEmptyComposeDraft,
  inferComposeStackName,
  isComposeDraftDirty,
  markComposeDraftSaved,
  reconcileComposeDraftAfterDeploy,
  removeComposeDraftEnvRow,
  resolveComposeStackLifecycleControls,
  updateComposeDraftEnvRow,
  updateComposeDraftStackName,
  updateComposeDraftYaml,
} from './composeDraftState';
import {
  buildDockerComposeStackRows,
  formatComposeStackUpdatedAt,
  isDockerComposeEngineHealthy,
  resolveDockerComposeEnginePresentation,
  shouldConfirmComposeStackNameSwitch,
} from './composeDisplayModel';
import type { DockerComposeStackDetail } from '../../lib/pluginWorkbenches';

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

test('delayed deploy response keeps subsequent same-stack edits dirty and never overwrites another stack', () => {
  let seq = 0;
  const nextId = () => `env-${++seq}`;

  // 1. Stack A edits YAML v1 and PORT=8081, then submits deploy
  let draftA = createComposeDraftFromDetail(SYNTHETIC_STACK_A_DETAIL, false, nextId);
  const yamlV1 = 'services:\n  web:\n    image: nginx:1.26\n    ports:\n      - "${PORT}:80"\n';
  const yamlV2 = 'services:\n  web:\n    image: nginx:1.27\n    ports:\n      - "${PORT}:80"\n';
  draftA = updateComposeDraftYaml(draftA, yamlV1);
  const portRow = draftA.envRows.find((row) => row.key === 'PORT');
  assert.ok(portRow);
  draftA = updateComposeDraftEnvRow(draftA, portRow.id, 'value', '8081');
  assert.equal(isComposeDraftDirty(draftA), true);

  const submittedV1 = createComposeSubmittedDraftSnapshot(draftA, 'stack-a');

  // 2. While v1 request is in-flight, user continues editing stack A to YAML v2
  const draftAV2 = updateComposeDraftYaml(draftA, yamlV2);
  assert.equal(isComposeDraftDirty(draftAV2), true);

  // When v1's delayed success arrives, v2 must remain unsaved (dirty) while baseline advances to v1
  const reconciledAV2 = reconcileComposeDraftAfterDeploy(draftAV2, submittedV1);
  assert.equal(reconciledAV2.selectedStack, 'stack-a');
  assert.equal(reconciledAV2.stackName, 'stack-a');
  assert.equal(reconciledAV2.yaml, yamlV2);
  assert.equal(reconciledAV2.baseline.yaml, yamlV1);
  assert.equal(
    isComposeDraftDirty(reconciledAV2),
    true,
    'post-submit YAML v2 must stay dirty after v1 response arrives',
  );

  // Also test subsequent env edit while v1 is in-flight
  const draftAPortV2 = updateComposeDraftEnvRow(draftA, portRow.id, 'value', '9090');
  const reconciledAPortV2 = reconcileComposeDraftAfterDeploy(draftAPortV2, submittedV1);
  assert.equal(reconciledAPortV2.envRows.find((row) => row.key === 'PORT')?.value, '9090');
  assert.equal(reconciledAPortV2.envRows.find((row) => row.key === 'PORT')?.dirty, true);
  assert.equal(
    isComposeDraftDirty(reconciledAPortV2),
    true,
    'post-submit PORT edit must stay dirty after v1 response arrives',
  );

  // 3. If user did not edit further before v1 succeeded, draft becomes clean
  const reconciledClean = reconcileComposeDraftAfterDeploy(draftA, submittedV1);
  assert.equal(reconciledClean.selectedStack, 'stack-a');
  assert.equal(reconciledClean.baseline.yaml, yamlV1);
  assert.equal(isComposeDraftDirty(reconciledClean), false);

  // 4. While v1 request is in-flight, user switches editor to stack B via "编辑"
  const stackBDetail: DockerComposeStackDetail = {
    stack: {
      name: 'stack-b',
      updatedAt: 1730000100,
      pendingUpdate: false,
      status: 'running',
      serviceCount: 1,
      runningCount: 1,
      totalCount: 1,
      hasEnv: false,
      envCount: 0,
    },
    yaml: 'services:\n  api:\n    image: alpine:3.20\n',
    hasSourceYaml: true,
    pendingUpdate: false,
    env: [],
  };
  const draftB = createComposeDraftFromDetail(stackBDetail, false, nextId);
  const reconciledB = reconcileComposeDraftAfterDeploy(draftB, submittedV1);
  assert.equal(reconciledB, draftB, 'stack A response must not mutate stack B editor state');
  assert.equal(reconciledB.selectedStack, 'stack-b');
  assert.equal(reconciledB.stackName, 'stack-b');
  assert.equal(reconciledB.yaml, stackBDetail.yaml);
  assert.equal(reconciledB.baseline.yaml, stackBDetail.yaml);
  assert.equal(isComposeDraftDirty(reconciledB), false);

  // 5. Renaming stackName away from stack-a while v1 is in-flight must also leave editor untouched
  const renamedDraft = updateComposeDraftStackName(draftA, 'stack-renamed');
  const reconciledRenamed = reconcileComposeDraftAfterDeploy(renamedDraft, submittedV1);
  assert.equal(reconciledRenamed, renamedDraft);
  assert.equal(isComposeDraftDirty(reconciledRenamed), true);
});

test('auto-named draft changed to another YAML name while deploy is in-flight preserves next deploy target B', () => {
  const yamlStackA = 'name: stack-a\nservices:\n  web:\n    image: nginx:1.25\n';
  const yamlStackAV2 = 'name: stack-a\nservices:\n  web:\n    image: nginx:1.26\n';
  const yamlStackB = 'name: stack-b\nservices:\n  web:\n    image: nginx:1.25\n';
  const yamlUnnamed = 'services:\n  web:\n    image: nginx:1.25\n';

  // 1. Blank stackName input; target is inferred from YAML (`name: stack-a`)
  let draft = createEmptyComposeDraft('');
  draft = updateComposeDraftYaml(draft, yamlStackA);
  const firstTarget = inferComposeStackName(draft.stackName, draft.yaml);
  assert.equal(firstTarget, 'stack-a');
  const submittedA = createComposeSubmittedDraftSnapshot(draft, firstTarget);

  // 2. While stack-a deploy is in-flight, user keeps stackName blank and edits YAML to `name: stack-b`
  const draftEditedToB = updateComposeDraftYaml(draft, yamlStackB);
  const afterDelayedA = reconcileComposeDraftAfterDeploy(draftEditedToB, submittedA);
  assert.equal(
    afterDelayedA,
    draftEditedToB,
    'delayed stack-a response must not overwrite blank stackName when YAML now targets stack-b',
  );
  assert.equal(afterDelayedA.stackName, '');
  assert.equal(afterDelayedA.selectedStack, null);
  assert.equal(afterDelayedA.yaml, yamlStackB);
  assert.equal(isComposeDraftDirty(afterDelayedA), true);

  // Crucial regression assertion: the second deploy submission resolves target to `stack-b`, not `stack-a`
  const secondTarget = inferComposeStackName(afterDelayedA.stackName, afterDelayedA.yaml);
  assert.equal(
    secondTarget,
    'stack-b',
    'second deploy submission must target stack-b instead of stale stack-a',
  );

  // 3. If user removed `name:` completely while stackName stays blank, delayed A also must not inject stack-a
  const draftRemovedName = updateComposeDraftYaml(draft, yamlUnnamed);
  const afterDelayedAUnnamed = reconcileComposeDraftAfterDeploy(draftRemovedName, submittedA);
  assert.equal(afterDelayedAUnnamed, draftRemovedName);
  assert.equal(afterDelayedAUnnamed.stackName, '');
  assert.equal(inferComposeStackName(afterDelayedAUnnamed.stackName, afterDelayedAUnnamed.yaml), '');

  // 4. Control: if user edited YAML for the SAME stack (`name: stack-a` v1 -> v2), baseline advances to v1 while v2 stays dirty
  const draftSameStackV2 = updateComposeDraftYaml(draft, yamlStackAV2);
  const afterDelayedASameStack = reconcileComposeDraftAfterDeploy(draftSameStackV2, submittedA);
  assert.equal(afterDelayedASameStack.selectedStack, 'stack-a');
  assert.equal(afterDelayedASameStack.stackName, 'stack-a');
  assert.equal(afterDelayedASameStack.yaml, yamlStackAV2);
  assert.equal(afterDelayedASameStack.baseline.yaml, yamlStackA);
  assert.equal(isComposeDraftDirty(afterDelayedASameStack), true);
  assert.equal(
    inferComposeStackName(afterDelayedASameStack.stackName, afterDelayedASameStack.yaml),
    'stack-a',
  );

  // 5. Control: if user made no edits after submitting auto-named stack-a, delayed success marks it cleanly saved
  const afterDelayedAClean = reconcileComposeDraftAfterDeploy(draft, submittedA);
  assert.equal(afterDelayedAClean.selectedStack, 'stack-a');
  assert.equal(afterDelayedAClean.stackName, 'stack-a');
  assert.equal(isComposeDraftDirty(afterDelayedAClean), false);
});

test('stack-name-only fill preserves existing YAML and env draft fields and prompts only when non-empty YAML changes target', () => {
  let seq = 0;
  const nextId = () => `env-${++seq}`;

  // 1. Empty YAML fills target stack name without confirmation
  const emptyDraft = createEmptyComposeDraft('');
  assert.equal(
    shouldConfirmComposeStackNameSwitch(emptyDraft.stackName, 'stack-b', emptyDraft.yaml),
    false,
  );
  const filledEmpty = updateComposeDraftStackName(emptyDraft, 'stack-b');
  assert.equal(filledEmpty.stackName, 'stack-b');
  assert.equal(filledEmpty.yaml, '');
  assert.equal(filledEmpty.envRows.length, 0);

  // 2. Loaded stack A with edited YAML + edited PORT + added env row + pendingCandidate
  let draftA = createComposeDraftFromDetail(SYNTHETIC_STACK_A_DETAIL, false, nextId);
  const customYaml = 'services:\n  web:\n    image: nginx:1.28\n    ports:\n      - "${PORT}:80"\n';
  draftA = updateComposeDraftYaml(draftA, customYaml);
  const portRow = draftA.envRows.find((r) => r.key === 'PORT');
  assert.ok(portRow);
  draftA = updateComposeDraftEnvRow(draftA, portRow.id, 'value', '9090');
  draftA = addComposeDraftEnvRow(draftA, nextId());
  const addedRow = draftA.envRows[draftA.envRows.length - 1];
  draftA = updateComposeDraftEnvRow(draftA, addedRow.id, 'key', 'CUSTOM_FLAG');
  draftA = updateComposeDraftEnvRow(draftA, addedRow.id, 'value', 'enabled');

  // Same target stack does not require confirmation
  assert.equal(
    shouldConfirmComposeStackNameSwitch(draftA.stackName, 'stack-a', draftA.yaml),
    false,
  );

  // Different target stack with non-empty YAML requires confirmation
  assert.equal(
    shouldConfirmComposeStackNameSwitch(draftA.stackName, 'stack-b', draftA.yaml),
    true,
  );

  // Confirming stack-name-only fill changes ONLY stackName while keeping YAML, envRows, candidate, sessionId, and baseline intact
  const filledToB = updateComposeDraftStackName(draftA, 'stack-b');
  assert.equal(filledToB.stackName, 'stack-b');
  assert.equal(filledToB.yaml, customYaml);
  assert.deepEqual(filledToB.envRows, draftA.envRows);
  assert.equal(filledToB.pendingCandidate, draftA.pendingCandidate);
  assert.equal(filledToB.selectedStack, draftA.selectedStack);
  assert.equal(filledToB.sessionId, draftA.sessionId);
  assert.equal(filledToB.revision, draftA.revision + 1);
  assert.equal(isComposeDraftDirty(filledToB), true);
  assert.equal(inferComposeStackName(filledToB.stackName, filledToB.yaml), 'stack-b');

  // 3. Pending-only unconfirmed creation rows still render in unified stack row model even with zero managed stacks
  const pendingOnlyRows = buildDockerComposeStackRows(
    [],
    [{ name: 'fresh-draft', kind: 'create', updatedAt: 1_762_650_000 }],
    [],
  );
  assert.equal(pendingOnlyRows.length, 1);
  assert.deepEqual(pendingOnlyRows[0], {
    name: 'fresh-draft',
    updatedAt: 1_762_650_000,
    pendingBadge: '新建待确认',
    containerCount: 0,
    runningContainerCount: 0,
  });
});

test('isDockerComposeEngineHealthy and resolveDockerComposeEnginePresentation separate active engine availability from managed copy state', () => {
  const managedReady = {
    available: true,
    source: 'managed_binary' as const,
    version: 'v2.40.3',
    binaryPath: '/data/plugin/dockerctl/bin/docker-compose',
    managedInstalled: true,
    managedBinaryPath: '/data/plugin/dockerctl/bin/docker-compose',
    managedTrusted: true,
    canUninstallManaged: true,
    defaultRelease: { version: 'v2.40.3', url: 'https://example.com', sha256: 'abc' },
  };
  assert.equal(isDockerComposeEngineHealthy(managedReady, false), true);
  assert.equal(isDockerComposeEngineHealthy(managedReady, true), false);
  assert.equal(isDockerComposeEngineHealthy(null, false), false);
  assert.equal(isDockerComposeEngineHealthy({ ...managedReady, available: false }, false), false);
  assert.equal(isDockerComposeEngineHealthy({ ...managedReady, managedTrusted: false }, false), false);

  // Native plugin available while managed copy is NOT installed (backend sets managedTrusted=false)
  const nativeWithoutManaged = {
    ...managedReady,
    available: true,
    source: 'native_plugin' as const,
    version: 'v2.32.4',
    binaryPath: '/usr/libexec/docker/cli-plugins/docker-compose',
    managedInstalled: false,
    managedTrusted: false,
    canUninstallManaged: false,
  };
  assert.equal(isDockerComposeEngineHealthy(nativeWithoutManaged, false), true);
  const nativePres = resolveDockerComposeEnginePresentation(nativeWithoutManaged, true);
  assert.equal(nativePres.activeAvailable, true);
  assert.equal(nativePres.statusBadge.label, '● 已就绪');
  assert.equal(nativePres.statusBadge.tone, 'hg-pill-ok');
  assert.equal(nativePres.activeEngineLabel, '原生插件 · v2.32.4');
  assert.equal(nativePres.managedCopyLabel, '受管副本：未安装');
  assert.equal(nativePres.managedCopyUntrusted, false);

  // External binary available while managed copy is NOT installed
  const externalWithoutManaged = {
    ...nativeWithoutManaged,
    source: 'external_binary' as const,
    binaryPath: '/usr/local/bin/docker-compose',
  };
  assert.equal(isDockerComposeEngineHealthy(externalWithoutManaged, false), true);
  const extPres = resolveDockerComposeEnginePresentation(externalWithoutManaged, true);
  assert.equal(extPres.activeAvailable, true);
  assert.equal(extPres.statusBadge.label, '● 已就绪');
  assert.equal(extPres.activeEngineLabel, '外部二进制 · v2.32.4');
  assert.equal(extPres.managedCopyLabel, '受管副本：未安装');

  // Native plugin available while an untrusted managed copy also exists on disk
  const nativeWithUntrustedManaged = {
    ...nativeWithoutManaged,
    managedInstalled: true,
    managedTrusted: false,
    canUninstallManaged: true,
  };
  assert.equal(isDockerComposeEngineHealthy(nativeWithUntrustedManaged, false), true);
  const nativeUntrustedPres = resolveDockerComposeEnginePresentation(nativeWithUntrustedManaged, true);
  assert.equal(nativeUntrustedPres.activeAvailable, true);
  assert.equal(nativeUntrustedPres.statusBadge.label, '● 已就绪');
  assert.equal(nativeUntrustedPres.managedCopyUntrusted, true);
  assert.match(nativeUntrustedPres.managedCopyLabel, /校验未通过/);

  // No active engine and untrusted managed copy
  const missingUntrusted = {
    ...managedReady,
    available: false,
    source: 'missing' as const,
    managedInstalled: true,
    managedTrusted: false,
  };
  assert.equal(isDockerComposeEngineHealthy(missingUntrusted, false), false);
  const missingUntrustedPres = resolveDockerComposeEnginePresentation(missingUntrusted, true);
  assert.equal(missingUntrustedPres.activeAvailable, false);
  assert.equal(missingUntrustedPres.statusBadge.tone, 'hg-pill-danger');
});

test('shouldConfirmComposeStackNameSwitch prompts only when YAML draft is non-empty and target stack changes', () => {
  assert.equal(shouldConfirmComposeStackNameSwitch('', 'media-stack', ''), false);
  assert.equal(shouldConfirmComposeStackNameSwitch('other-stack', 'media-stack', '   \n  '), false);
  assert.equal(shouldConfirmComposeStackNameSwitch('media-stack', 'media-stack', 'services:\n  web:\n    image: nginx'), false);
  assert.equal(shouldConfirmComposeStackNameSwitch('media-stack', 'home-automation', 'services:\n  web:\n    image: nginx'), true);
  assert.equal(shouldConfirmComposeStackNameSwitch('', 'home-automation', 'services:\n  web:\n    image: nginx'), true);
});

test('buildDockerComposeStackRows merges stacks, unconfirmed deployments, and associated container counts', () => {
  const rows = buildDockerComposeStackRows(
    [
      { name: 'media-stack', updatedAt: 1_762_600_000 },
      { name: 'home-automation', updatedAt: 1_762_500_000_000, pendingUpdate: true },
    ],
    [
      { name: 'home-automation', kind: 'update', updatedAt: 1_762_550_000 },
      { name: 'fresh-draft', kind: 'create', updatedAt: 1_762_650_000 },
    ],
    [
      {
        id: 'c1',
        name: 'jellyfin',
        image: 'jellyfin/jellyfin:latest',
        state: 'running',
        statusText: 'Up',
        ports: '8096',
        cpuPercent: 1,
        memoryText: '200 MB',
        restartPolicy: 'unless-stopped',
        composeProject: 'media-stack',
      },
      {
        id: 'c2',
        name: 'sonarr',
        image: 'lscr.io/linuxserver/sonarr:latest',
        state: 'exited',
        statusText: 'Exited',
        ports: '8989',
        cpuPercent: 0,
        memoryText: '0 MB',
        restartPolicy: 'unless-stopped',
        composeProject: 'media-stack',
      },
    ],
  );
  assert.equal(rows.length, 3);
  assert.deepEqual(rows[0], {
    name: 'media-stack',
    updatedAt: 1_762_600_000,
    pendingBadge: null,
    containerCount: 2,
    runningContainerCount: 1,
  });
  assert.deepEqual(rows[1], {
    name: 'home-automation',
    updatedAt: 1_762_500_000_000,
    pendingBadge: '更新待确认',
    containerCount: 0,
    runningContainerCount: 0,
  });
  assert.deepEqual(rows[2], {
    name: 'fresh-draft',
    updatedAt: 1_762_650_000,
    pendingBadge: '新建待确认',
    containerCount: 0,
    runningContainerCount: 0,
  });
  assert.equal(formatComposeStackUpdatedAt(0), '--');
  assert.equal(formatComposeStackUpdatedAt(Number.NaN), '--');
  assert.match(formatComposeStackUpdatedAt(1_762_600_000), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
  assert.match(formatComposeStackUpdatedAt(1_762_600_000_000), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
});
