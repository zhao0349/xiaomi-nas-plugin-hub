import { isOperationActive, type OperationSnapshot } from '../../../frontend/src/lib/operationState';

function latestOperationSnapshot(known: OperationSnapshot | undefined, incoming: OperationSnapshot): OperationSnapshot {
  if (known && isOperationActive(incoming) && (!isOperationActive(known) || known.updatedAtMs > incoming.updatedAtMs)) {
    return known;
  }
  return incoming;
}

export function mergeOperationDetails(
  knownOperations: readonly OperationSnapshot[],
  updates: ReadonlyMap<string, OperationSnapshot | null>,
): OperationSnapshot[] {
  const byId = new Map(knownOperations.map((op) => [op.operationId, op]));
  for (const [id, snapshot] of updates) {
    if (snapshot) {
      byId.set(id, latestOperationSnapshot(byId.get(id), snapshot));
    } else {
      byId.delete(id);
    }
  }
  return [...byId.values()];
}

export function mergeOverviewOperations(
  overview: OperationSnapshot[],
  knownOperations: readonly OperationSnapshot[],
  sessionIds: ReadonlySet<string>,
): OperationSnapshot[] {
  const knownById = new Map(knownOperations.map((op) => [op.operationId, op]));
  const overviewIds = new Set(overview.map((op) => op.operationId));
  return [
    ...overview.map((op) => latestOperationSnapshot(knownById.get(op.operationId), op)),
    ...knownOperations.filter((op) => sessionIds.has(op.operationId) && !overviewIds.has(op.operationId)),
  ];
}
