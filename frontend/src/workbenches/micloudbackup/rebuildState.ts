/** Shared rebuild UI contract. Server remains authoritative for directory ownership and every conflict choice. */
export type RebuildDecision = 'keep_cloud' | 'keep_local' | 'keep_both';
export type RebuildPhase = 'scanning' | 'ready' | 'applying' | 'completed' | 'failed' | 'cancelled' | 'expired';
export type RebuildEntryStatus = 'identical' | 'local_only' | 'cloud_only' | 'different' | 'unknown' | 'type_conflict';

export interface RebuildEntry {
  relPath: string;
  decisionKey?: string;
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

/** Only explicit choices (group or per-path override) can reach confirmation. */
export function buildRebuildDecisions(
  snapshot: RebuildSnapshot | null, selections: Readonly<Record<string, RebuildDecision | ''>>,
  overrides: ReadonlyMap<string, RebuildDecision> = new Map(),
): Record<string, RebuildDecision> | null {
  if (snapshot?.state !== 'ready' || snapshot.complete !== true || !snapshot.entries || !snapshot.issues || snapshot.issues.length) return null;
  const choices = new Map<string, RebuildDecision>();
  const counts = new Map<RebuildDecision, number>();
  for (const group of groupRebuildEntries(snapshot.entries).filter(g => isRebuildConflict(g.status))) {
    for (const entry of group.entries) {
      const key = entry.decisionKey ?? entry.relPath;
      const value = overrides.get(key) || selections[group.id];
      if (!value || !group.choices.includes(value) || choices.has(key)) return null;
      choices.set(key, value);
      counts.set(value, (counts.get(value) ?? 0) + 1);
    }
  }
  if (!choices.size) return {};
  // A normal local filename may itself be '*'. Make its choice the default.
  const common = choices.get('*') ?? [...counts].sort((a, b) => b[1] - a[1])[0][0];
  const encoded = Object.create(null) as Record<string, RebuildDecision>;
  encoded['*'] = common;
  for (const [key, value] of choices) if (value !== common) encoded[key] = value;
  return encoded;
}

export function rebuildIsActive(state?: RebuildPhase): boolean {
  return state === 'scanning' || state === 'applying';
}

export function rebuildMayCancel(state?: RebuildPhase): boolean {
  return rebuildIsActive(state) || state === 'ready';
}
