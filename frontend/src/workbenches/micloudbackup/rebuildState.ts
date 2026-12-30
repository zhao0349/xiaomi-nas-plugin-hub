/** Shared rebuild UI contract. Server remains authoritative for directory ownership and every conflict choice. */
export type RebuildDecision = 'keep_cloud' | 'keep_local' | 'keep_both';
export type RebuildPhase = 'scanning' | 'ready' | 'applying' | 'completed' | 'failed' | 'cancelled' | 'expired';
export type RebuildEntryStatus = 'identical' | 'local_only' | 'cloud_only' | 'different' | 'unknown' | 'type_conflict';

export interface RebuildEntry {
  relPath: string;
  decisionKey?: string;
  copyWith?: string;
  private?: boolean;
  status: RebuildEntryStatus;
  reason?: string;
  hasLocal?: boolean;
  allowedDecisions?: RebuildDecision[];
}

export interface RebuildSnapshot {
  previewId: string;
  state: RebuildPhase;
  expiresAt?: number;
  progress?: { phase?: string; scanned?: number; total?: number };
  complete?: boolean;
  entries?: RebuildEntry[];
  issues?: { relPath: string; reason: string; private?: boolean }[];
  evidenceStatus?: string;
  taskId?: string;
  retainedCount?: number;
  error?: string;
  errorCode?: string;
}

export const REBUILD_DECISION_LABELS: Record<RebuildDecision, string> = {
  keep_cloud: '保留云端版本',
  keep_local: '保留本地版本',
  keep_both: '保留两者，另存副本',
};
const DECISIONS: readonly RebuildDecision[] = ['keep_cloud', 'keep_local', 'keep_both'];
export const REBUILD_STATUS_LABELS: Record<RebuildEntryStatus, string> = {
  identical: '已核验可复用',
  local_only: '仅本地存在',
  cloud_only: '仅云端存在',
  different: '文件内容不同',
  unknown: '摘要或归属未能证明',
  type_conflict: '文件和目录同名冲突',
};

export interface RebuildGroup {
  id: string;
  status: RebuildEntryStatus;
  choices: RebuildDecision[];
  entries: RebuildEntry[];
}

/** Group by both conflict type and actual supported actions. Missing/unknown
 * choices never become permission to modify a local object. */
export function groupRebuildEntries(entries: readonly RebuildEntry[]): RebuildGroup[] {
  const groups = new Map<string, RebuildGroup>();
  for (const entry of entries) {
    const choices = DECISIONS.filter(choice => entry.allowedDecisions?.includes(choice));
    const id = entry.status + ':' + choices.join(',');
    const group = groups.get(id) ?? { id, status: entry.status, choices, entries: [] };
    group.entries.push(entry);
    groups.set(id, group);
  }
  return [...groups.values()];
}

export function isRebuildConflict(status: RebuildEntryStatus): boolean {
  return status !== 'identical' && status !== 'local_only' && status !== 'cloud_only';
}

type Selections = Readonly<Record<string, RebuildDecision | ''>>;
type Overrides = ReadonlyMap<string, RebuildDecision>;

/** Sidecars follow the primary only when it will be copied. */
export function copiedPrimaries(groups: RebuildGroup[], selections: Selections, overrides: Overrides): Set<string> {
  const copied = new Set<string>();
  for (const group of groups) for (const entry of group.entries) {
    const key = entry.decisionKey ?? entry.relPath;
    if ((overrides.get(key) ?? selections[group.id]) === 'keep_both') copied.add(key);
  }
  return copied;
}

/** Send group choices once, however many paths they cover. Keys in decisions
 * are literal path overrides, including a file whose name is '*'. */
export function buildRebuildDecisions(snapshot: RebuildSnapshot | null, selections: Selections, overrides: Overrides = new Map()) {
  if (snapshot?.state !== 'ready' || snapshot.complete !== true || !snapshot.entries || !snapshot.issues || snapshot.issues.length) return null;
  const groups = groupRebuildEntries(snapshot.entries);
  const copied = copiedPrimaries(groups, selections, overrides);
  const groupDefaults: Record<string, RebuildDecision> = Object.create(null);
  const decisions: Record<string, RebuildDecision> = Object.create(null);
  const seen = new Set<string>();
  for (const group of groups.filter(g => isRebuildConflict(g.status))) {
    const fallback = selections[group.id];
    if (fallback) {
      if (!group.choices.includes(fallback)) return null;
      groupDefaults[group.id] = fallback;
    }
    for (const entry of group.entries) {
      const key = entry.decisionKey ?? entry.relPath;
      const linked = entry.copyWith !== undefined && copied.has(entry.copyWith);
      const choice = linked ? 'keep_both' : overrides.get(key) ?? fallback;
      if (!choice || !group.choices.includes(choice) || seen.has(key)) return null;
      seen.add(key);
      if (!linked && choice !== fallback) decisions[key] = choice;
    }
  }
  return { groupDefaults, decisions };
}

export function rebuildConfirmFits(body: unknown): boolean {
  return new TextEncoder().encode(JSON.stringify(body)).byteLength <= 65_536;
}

export function rebuildIsActive(state?: RebuildPhase): boolean {
  return state === 'scanning' || state === 'applying';
}

export function rebuildMayCancel(state?: RebuildPhase): boolean {
  return rebuildIsActive(state) || state === 'ready';
}
