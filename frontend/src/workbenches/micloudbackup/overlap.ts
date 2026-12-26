import {
  recorderCategoryLabel,
  type MiCloudDirPreset,
  type MiCloudMediaFilter,
  type MiCloudRecorderCategory,
  type MiCloudTaskSummary,
  type MiCloudTaskType,
} from './types';

export const SYSTEM_ALBUM_LABELS: Record<string, string> = {
  '1': '相机',
  '2': '屏幕截图',
  '1000': '私密相册',
};

export interface TaskOverlapDraft {
  id?: string;
  taskType?: MiCloudTaskType;
  accountId: string;
  targetDir: string;
  dirPreset: MiCloudDirPreset;
  mediaFilter?: MiCloudMediaFilter;
  selectedAlbumIds: string[];
  selectedSharedAlbumIds: string[];
  selectedCategories?: MiCloudRecorderCategory[];
  includePrivateAlbum: boolean;
  privateEffectivePath: string;
}

function mediaFiltersOverlap(a?: MiCloudMediaFilter, b?: MiCloudMediaFilter): boolean {
  const fa = a || 'all';
  const fb = b || 'all';
  if (fa === 'all' || fb === 'all') return true;
  return fa === fb;
}

export interface TaskOverlapEntry {
  task: MiCloudTaskSummary;
  sameDestLabels: string[];
  diffDestLabels: string[];
  overlapCount: number;
}

export function normalizeLogicalPath(path: string): string {
  const trimmed = String(path || '').trim();
  if (!trimmed) return '';
  const collapsed = trimmed.replace(/\/{2,}/g, '/');
  if (collapsed === '/') return '/';
  return collapsed.replace(/\/+$/, '') || '/';
}

function resolveAlbumLabel(albumId: string, albumNameMap?: Record<string, string>): string {
  const mapped = albumNameMap?.[albumId];
  if (mapped && mapped.trim()) return mapped.trim();
  if (SYSTEM_ALBUM_LABELS[albumId]) return SYSTEM_ALBUM_LABELS[albumId];
  return `相册 ${albumId.slice(-6)}`;
}

export function formatOverlapLabelPreview(labels: string[], maxShown = 3, unit = '个相册'): string {
  if (labels.length === 0) return '';
  if (labels.length <= maxShown) {
    return labels.join('、');
  }
  return `${labels.slice(0, maxShown).join('、')} 等 ${labels.length} ${unit}`;
}

export function computeTaskOverlaps(
  draft: TaskOverlapDraft,
  existingTasks: MiCloudTaskSummary[],
  albumNameMap?: Record<string, string>,
): TaskOverlapEntry[] {
  if (!draft.accountId) return [];
  const draftType: MiCloudTaskType = draft.taskType === 'recorder' ? 'recorder' : 'gallery';
  const draftTarget = normalizeLogicalPath(draft.targetDir);

  if (draftType === 'recorder') {
    const draftCats = new Set((draft.selectedCategories || []).map(String).filter(Boolean));
    if (draftCats.size === 0) return [];
    const results: TaskOverlapEntry[] = [];
    for (const other of existingTasks) {
      if (draft.id && other.id === draft.id) continue;
      if (other.accountId !== draft.accountId) continue;
      if ((other.taskType || 'gallery') !== 'recorder') continue;

      const otherTarget = normalizeLogicalPath(other.targetDir);
      const sameDest = draftTarget !== '' && draftTarget === otherTarget && draft.dirPreset === other.dirPreset;
      const otherCats = new Set((other.selectedCategories || []).map(String).filter(Boolean));
      const sameDestLabels: string[] = [];
      const diffDestLabels: string[] = [];
      for (const cat of draftCats) {
        if (otherCats.has(cat)) {
          const label = recorderCategoryLabel(cat);
          if (sameDest) {
            sameDestLabels.push(label);
          } else {
            diffDestLabels.push(label);
          }
        }
      }
      const overlapCount = sameDestLabels.length + diffDestLabels.length;
      if (overlapCount > 0) {
        results.push({ task: other, sameDestLabels, diffDestLabels, overlapCount });
      }
    }
    return results;
  }

  const draftNormal = new Set(draft.selectedAlbumIds.map(String).filter((id) => id && id !== '1000'));
  const draftShared = new Set(draft.selectedSharedAlbumIds.map(String).filter(Boolean));
  const draftPrivatePath = normalizeLogicalPath(draft.privateEffectivePath);

  const results: TaskOverlapEntry[] = [];
  for (const other of existingTasks) {
    if (draft.id && other.id === draft.id) continue;
    if (other.accountId !== draft.accountId) continue;
    if ((other.taskType || 'gallery') !== 'gallery') continue;
    if (!mediaFiltersOverlap(draft.mediaFilter, other.mediaFilter)) continue;

    const sameDestLabels: string[] = [];
    const diffDestLabels: string[] = [];
    const otherTarget = normalizeLogicalPath(other.targetDir);
    const sameNormalDest = draftTarget !== '' && draftTarget === otherTarget && draft.dirPreset === other.dirPreset;

    const otherNormal = new Set((other.selectedAlbumIds || []).map(String).filter((id) => id && id !== '1000'));
    for (const id of draftNormal) {
      if (otherNormal.has(id)) {
        const label = resolveAlbumLabel(id, albumNameMap);
        if (sameNormalDest) {
          sameDestLabels.push(label);
        } else {
          diffDestLabels.push(label);
        }
      }
    }

    const otherShared = new Set((other.selectedSharedAlbumIds || []).map(String).filter(Boolean));
    for (const id of draftShared) {
      if (otherShared.has(id)) {
        const label = `${resolveAlbumLabel(id, albumNameMap)}（共享）`;
        if (sameNormalDest) {
          sameDestLabels.push(label);
        } else {
          diffDestLabels.push(label);
        }
      }
    }

    if (draft.includePrivateAlbum && other.includePrivateAlbum) {
      const otherPrivatePath = normalizeLogicalPath(other.privateEffectivePath);
      const privLabel = resolveAlbumLabel('1000', albumNameMap);
      if (draftPrivatePath !== '' && draftPrivatePath === otherPrivatePath) {
        sameDestLabels.push(privLabel);
      } else {
        diffDestLabels.push(privLabel);
      }
    }

    const overlapCount = sameDestLabels.length + diffDestLabels.length;
    if (overlapCount > 0) {
      results.push({ task: other, sameDestLabels, diffDestLabels, overlapCount });
    }
  }
  return results;
}
