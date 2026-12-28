/** Shared offline rebuild UI contract. Server remains authoritative for directory ownership and every conflict choice. */
export type RebuildDecision = 'keep_cloud' | 'keep_local' | 'keep_both';
export type RebuildPhase = 'scanning' | 'ready' | 'applying' | 'completed' | 'failed' | 'cancelled' | 'expired';
export type RebuildEntryStatus = 'identical' | 'local_only' | 'cloud_only' | 'different' | 'unknown' | 'type_conflict';

export interface RebuildEntry {
  relPath: string;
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
  issues?: { relPath: string; reason: string }[];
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

/** Explicit group choices only; do not submit partial plans or implicitly choose a default.
 * Compress the most common explicit choice into the legacy planner's wildcard. */
export function buildRebuildDecisions(
  snapshot: RebuildSnapshot | null, selections: Readonly<Record<string, RebuildDecision | ''>>,
): Record<string, RebuildDecision> | null {
  if (snapshot?.state !== 'ready' || snapshot.complete !== true || !snapshot.entries || !snapshot.issues || snapshot.issues.length) return null;
  const groups = groupRebuildEntries(snapshot.entries).filter(g => isRebuildConflict(g.status));
  if (groups.length === 0) return {};
  const counts = new Map<RebuildDecision, number>();
  for (const group of groups) {
    const value = selections[group.id];
    if (!value || !group.choices.includes(value)) return null;
    counts.set(value, (counts.get(value) ?? 0) + group.entries.length);
  }
  const common = [...counts].sort((a,b) => b[1] - a[1])[0][0];
  // An arbitrary valid filename can equal a JavaScript object prototype property.
  // Use a null-prototype dictionary, and refuse an unrepresentable wildcard override.
  const choices = Object.create(null) as Record<string, RebuildDecision>;
  choices['*'] = common;
  for (const group of groups) {
    const value = selections[group.id] as RebuildDecision;
    if (value === common) continue;
    for (const entry of group.entries) {
      if (entry.relPath === '*') return null;
      choices[entry.relPath] = value;
    }
  }
  return choices;
}

export function rebuildIsActive(state?: RebuildPhase): boolean {
  return state === 'scanning' || state === 'applying';
}

export function rebuildMayCancel(state?: RebuildPhase): boolean {
  return rebuildIsActive(state) || state === 'ready';
}
