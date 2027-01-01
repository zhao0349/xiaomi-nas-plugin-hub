import type {
  DockerComposeEnvEntry,
  DockerComposeStackDetail,
} from '../workbenches/docker/composeModel';

export interface ComposeEnvDraftRow {
  id: string;
  key: string;
  value: string;
  secret: boolean;
  masked: boolean;
  keepExisting: boolean;
  originalKey?: string;
  dirty: boolean;
}

export interface ComposeDraftBaseline {
  selectedStack: string | null;
  stackName: string;
  yaml: string;
  envRows: Array<{
    originalKey: string;
    key: string;
  }>;
}

export interface ComposeDraftState {
  sessionId: number;
  revision: number;
  selectedStack: string | null;
  stackName: string;
  yaml: string;
  envRows: ComposeEnvDraftRow[];
  envRevealed: boolean;
  hasSourceYaml: boolean;
  pendingCandidate: string | null;
  baseline: ComposeDraftBaseline;
}

export interface ComposeSubmittedEnvRowSnapshot {
  id: string;
  key: string;
  value: string;
  keepExisting: boolean;
}

export interface ComposeSubmittedDraftSnapshot {
  sessionId: number;
  revision: number;
  resolvedStack: string;
  submittedStackName: string;
  yaml: string;
  envRows: ComposeSubmittedEnvRowSnapshot[];
}

export type PendingComposeSwitchAction =
  | { kind: 'load'; stackName: string; switchTab?: boolean }
  | { kind: 'new' };

let nextDraftSessionId = 1;

export function createEmptyComposeDraft(stackName = ''): ComposeDraftState {
  return {
    sessionId: nextDraftSessionId++,
    revision: 0,
    selectedStack: null,
    stackName,
    yaml: '',
    envRows: [],
    envRevealed: false,
    hasSourceYaml: true,
    pendingCandidate: null,
    baseline: {
      selectedStack: null,
      stackName,
      yaml: '',
      envRows: [],
    },
  };
}

export function createComposeDraftFromDetail(
  detail: DockerComposeStackDetail,
  reveal: boolean,
  nextRowId: () => string,
): ComposeDraftState {
  const envRows: ComposeEnvDraftRow[] = detail.env.map((entry) => ({
    id: nextRowId(),
    key: entry.key,
    value: entry.value,
    secret: entry.secret,
    masked: entry.masked,
    keepExisting: entry.masked,
    originalKey: entry.key,
    dirty: false,
  }));
  return {
    sessionId: nextDraftSessionId++,
    revision: 0,
    selectedStack: detail.stack.name,
    stackName: detail.stack.name,
    yaml: detail.yaml,
    envRows,
    envRevealed: reveal,
    hasSourceYaml: detail.hasSourceYaml,
    pendingCandidate: detail.candidateYaml ?? null,
    baseline: {
      selectedStack: detail.stack.name,
      stackName: detail.stack.name,
      yaml: detail.yaml,
      envRows: envRows.map((row) => ({
        originalKey: row.originalKey ?? row.key,
        key: row.key,
      })),
    },
  };
}

export function isComposeDraftDirty(draft: ComposeDraftState): boolean {
  if (draft.stackName !== draft.baseline.stackName) {
    return true;
  }
  if (draft.yaml !== draft.baseline.yaml) {
    return true;
  }
  if (draft.envRows.length !== draft.baseline.envRows.length) {
    return true;
  }
  for (let i = 0; i < draft.envRows.length; i += 1) {
    const row = draft.envRows[i];
    const base = draft.baseline.envRows[i];
    if (row.dirty) {
      return true;
    }
    if ((row.originalKey ?? row.key) !== base.originalKey || row.key !== base.key) {
      return true;
    }
  }
  return false;
}

export function updateComposeDraftStackName(
  draft: ComposeDraftState,
  stackName: string,
): ComposeDraftState {
  return { ...draft, revision: draft.revision + 1, stackName };
}

export function updateComposeDraftYaml(
  draft: ComposeDraftState,
  yaml: string,
): ComposeDraftState {
  return { ...draft, revision: draft.revision + 1, yaml };
}

export function addComposeDraftEnvRow(
  draft: ComposeDraftState,
  rowId: string,
): ComposeDraftState {
  return {
    ...draft,
    revision: draft.revision + 1,
    envRows: [
      ...draft.envRows,
      {
        id: rowId,
        key: '',
        value: '',
        secret: false,
        masked: false,
        keepExisting: false,
        dirty: true,
      },
    ],
  };
}

export function updateComposeDraftEnvRow(
  draft: ComposeDraftState,
  rowId: string,
  field: 'key' | 'value',
  nextVal: string,
): ComposeDraftState {
  return {
    ...draft,
    revision: draft.revision + 1,
    envRows: draft.envRows.map((row) => {
      if (row.id !== rowId) {
        return row;
      }
      if (field === 'key') {
        return { ...row, key: nextVal, keepExisting: false, dirty: true };
      }
      return { ...row, value: nextVal, masked: false, keepExisting: false, dirty: true };
    }),
  };
}

export function removeComposeDraftEnvRow(
  draft: ComposeDraftState,
  rowId: string,
): ComposeDraftState {
  return {
    ...draft,
    revision: draft.revision + 1,
    envRows: draft.envRows.filter((row) => row.id !== rowId),
  };
}

/**
 * Merges server-provided env entries for secret reveal/hide toggle.
 * Only unedited (`!row.dirty`) rows are updated; YAML, stack name, candidate YAML,
 * added/removed rows, and any user-edited rows are strictly preserved.
 */
export function applyComposeEnvRevealUpdate(
  draft: ComposeDraftState,
  serverEnv: readonly DockerComposeEnvEntry[] | null,
  nextReveal: boolean,
): ComposeDraftState {
  const byKey = new Map<string, DockerComposeEnvEntry>();
  if (serverEnv) {
    for (const entry of serverEnv) {
      byKey.set(entry.key, entry);
    }
  }
  const nextRows = draft.envRows.map((row) => {
    if (row.dirty) {
      return row;
    }
    const lookupKey = row.originalKey ?? row.key;
    const serverEntry = byKey.get(lookupKey);
    if (serverEntry) {
      return {
        ...row,
        value: serverEntry.value,
        secret: serverEntry.secret,
        masked: serverEntry.masked,
        keepExisting: serverEntry.masked,
      };
    }
    if (!nextReveal && row.secret) {
      return {
        ...row,
        value: '',
        masked: true,
        keepExisting: true,
      };
    }
    return row;
  });
  return {
    ...draft,
    envRows: nextRows,
    envRevealed: nextReveal,
  };
}

export function createComposeSubmittedDraftSnapshot(
  draft: ComposeDraftState,
  resolvedStack: string,
): ComposeSubmittedDraftSnapshot {
  return {
    sessionId: draft.sessionId,
    revision: draft.revision,
    resolvedStack,
    submittedStackName: draft.stackName,
    yaml: draft.yaml,
    envRows: draft.envRows
      .filter((row) => Boolean(row.key.trim()))
      .map((row) => ({
        id: row.id,
        key: row.key.trim(),
        value: row.value,
        keepExisting: row.keepExisting,
      })),
  };
}

export function markComposeDraftSaved(
  draft: ComposeDraftState,
  resolvedStack: string,
): ComposeDraftState {
  const nextRows = draft.envRows
    .filter((row) => Boolean(row.key.trim()))
    .map((row) => {
      const trimmedKey = row.key.trim();
      return {
        ...row,
        key: trimmedKey,
        originalKey: trimmedKey,
        dirty: false,
      };
    });
  return {
    ...draft,
    selectedStack: resolvedStack,
    stackName: resolvedStack,
    envRows: nextRows,
    baseline: {
      selectedStack: resolvedStack,
      stackName: resolvedStack,
      yaml: draft.yaml,
      envRows: nextRows.map((row) => ({
        originalKey: row.originalKey ?? row.key,
        key: row.key,
      })),
    },
  };
}

const COMPOSE_YAML_TOP_LEVEL_NAME_RE =
  /^name[ \t]*:[ \t]*['"]?([A-Za-z0-9][A-Za-z0-9_-]{1,63})['"]?[ \t]*(?:#.*)?\r?$/m;

/**
 * Resolves the target Compose stack name using the same precedence as deploy submission:
 * explicit stack name input first, otherwise the top-level `name:` field in YAML.
 */
export function inferComposeStackName(stackName: string, yaml: string): string {
  const manual = stackName.trim().toLowerCase();
  if (manual) {
    return manual;
  }
  const nameMatch = yaml.match(COMPOSE_YAML_TOP_LEVEL_NAME_RE);
  if (nameMatch) {
    return nameMatch[1].toLowerCase();
  }
  return '';
}

/**
 * Reconciles editor draft state when a Compose deploy completes successfully.
 * - If the editor switched to another stack/session, renamed away from the
 *   submitted stack, or (while auto-naming from YAML) changed the YAML target
 *   to another stack, the current editor state is left completely untouched.
 * - If no edits happened after submission (`revision` matches), marks the draft
 *   cleanly saved.
 * - If the user continued editing the same stack after submission, advances the
 *   saved baseline to the submitted snapshot while preserving all post-submit
 *   YAML and env edits as unsaved.
 */
export function reconcileComposeDraftAfterDeploy(
  draft: ComposeDraftState,
  snapshot: ComposeSubmittedDraftSnapshot,
): ComposeDraftState {
  if (draft.sessionId !== snapshot.sessionId) {
    return draft;
  }
  const resolvedStackNorm = snapshot.resolvedStack.trim().toLowerCase();
  const currentStackNorm = draft.stackName.trim().toLowerCase();
  const submittedStackNorm = snapshot.submittedStackName.trim().toLowerCase();
  if (currentStackNorm === '') {
    const currentInferredTarget = inferComposeStackName(draft.stackName, draft.yaml);
    if (currentInferredTarget !== resolvedStackNorm) {
      return draft;
    }
  } else if (
    currentStackNorm !== submittedStackNorm &&
    currentStackNorm !== resolvedStackNorm
  ) {
    return draft;
  }
  if (draft.revision === snapshot.revision) {
    return markComposeDraftSaved(draft, snapshot.resolvedStack);
  }
  const submittedById = new Map<string, ComposeSubmittedEnvRowSnapshot>();
  for (const row of snapshot.envRows) {
    submittedById.set(row.id, row);
  }
  const nextRows = draft.envRows.map((row) => {
    if (!row.dirty) {
      return row;
    }
    const submittedRow = submittedById.get(row.id);
    const trimmedKey = row.key.trim();
    if (
      submittedRow &&
      trimmedKey === submittedRow.key &&
      row.value === submittedRow.value &&
      row.keepExisting === submittedRow.keepExisting
    ) {
      return {
        ...row,
        key: trimmedKey,
        originalKey: trimmedKey,
        dirty: false,
      };
    }
    return row;
  });
  const nextStackName =
    currentStackNorm === '' || currentStackNorm === resolvedStackNorm
      ? snapshot.resolvedStack
      : draft.stackName;
  return {
    ...draft,
    selectedStack: snapshot.resolvedStack,
    stackName: nextStackName,
    envRows: nextRows,
    baseline: {
      selectedStack: snapshot.resolvedStack,
      stackName: snapshot.resolvedStack,
      yaml: snapshot.yaml,
      envRows: snapshot.envRows.map((row) => ({
        originalKey: row.key,
        key: row.key,
      })),
    },
  };
}

export function buildComposeEnvPayload(
  rows: readonly ComposeEnvDraftRow[],
): Array<{ key: string; value: string; keepExisting?: boolean }> {
  return rows
    .map((row) => ({
      key: row.key.trim(),
      value: row.value,
      ...(row.keepExisting ? { keepExisting: true } : {}),
    }))
    .filter((row) => Boolean(row.key));
}

export type ComposeStackPrimaryAction = 'start' | 'redeploy';

export interface ComposeStackLifecycleControls {
  isEmptyStack: boolean;
  primaryAction: ComposeStackPrimaryAction;
  canStart: boolean;
  canStop: boolean;
  canRestart: boolean;
  canRedeploy: boolean;
}

/**
 * Resolves valid lifecycle actions for a managed Compose stack.
 * `docker compose start/stop/restart` only operates on existing containers;
 * a config-retained empty stack (e.g. after `compose down` with `removeConfig: false`)
 * must redeploy via `POST /api/compose/up` instead of calling `start`.
 */
export function resolveComposeStackLifecycleControls(stack: {
  status?: string;
  runningCount?: number;
  totalCount?: number;
}): ComposeStackLifecycleControls {
  const totalCount = Math.max(0, Number(stack.totalCount ?? 0));
  const runningCount = Math.max(0, Number(stack.runningCount ?? 0));
  const isEmptyStack = stack.status === 'empty' || totalCount === 0;
  if (isEmptyStack) {
    return {
      isEmptyStack: true,
      primaryAction: 'redeploy',
      canStart: false,
      canStop: false,
      canRestart: false,
      canRedeploy: true,
    };
  }
  return {
    isEmptyStack: false,
    primaryAction: 'start',
    canStart: stack.status !== 'running',
    canStop: runningCount > 0,
    canRestart: true,
    canRedeploy: false,
  };
}
