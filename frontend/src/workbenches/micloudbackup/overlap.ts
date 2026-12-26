import {
  recorderCategoryLabel,
  type MiCloudDirPreset,
  type MiCloudDriveScope,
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
  driveScope?: MiCloudDriveScope;
  selectedDriveFolderIds?: string[];
  includeDriveRootFiles?: boolean;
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
  driveFolderNameMap?: Record<string, string>,
): TaskOverlapEntry[] {
  if (!draft.accountId) return [];
  const draftType: MiCloudTaskType = draft.taskType || 'gallery';
  const draftTarget = normalizeLogicalPath(draft.targetDir);

  if (
    draftType === 'note' ||
    draftType === 'contact' ||
    draftType === 'sms' ||
    draftType === 'calllog'
  ) {
    const labelMap: Record<string, string> = {
      note: '云笔记',
      contact: '通讯录',
      sms: '短信',
      calllog: '通话记录',
    };
    const draftPriv = draftType === 'note' && draft.includePrivateAlbum ? normalizeLogicalPath(draft.privateEffectivePath) : '';
    const results: TaskOverlapEntry[] = [];
    for (const other of existingTasks) {
      if (draft.id && other.id === draft.id) continue;
      if (other.accountId !== draft.accountId) continue;
      if ((other.taskType || 'gallery') !== draftType) continue;

      const sameDestLabels: string[] = [];
      const diffDestLabels: string[] = [];
      const otherTarget = normalizeLogicalPath(other.targetDir);
      if (draftTarget !== '' && draftTarget === otherTarget) {
        sameDestLabels.push(labelMap[draftType]);
      } else {
        diffDestLabels.push(labelMap[draftType]);
      }
      if (draftType === 'note' && draft.includePrivateAlbum && other.includePrivateNotes) {
        const otherPriv = normalizeLogicalPath(other.privateEffectivePath);
        if (draftPriv !== '' && draftPriv === otherPriv) {
          sameDestLabels.push('私密笔记');
        } else {
          diffDestLabels.push('私密笔记');
        }
      }
      const overlapCount = sameDestLabels.length + diffDestLabels.length;
      if (overlapCount > 0) {
        results.push({ task: other, sameDestLabels, diffDestLabels, overlapCount });
      }
    }
    return results;
  }

  if (draftType === 'drive') {
    const draftScope: MiCloudDriveScope = draft.driveScope === 'selected' ? 'selected' : 'all';
    const draftFolders = new Set((draft.selectedDriveFolderIds || []).map(String).filter(Boolean));
    const draftRoot = draftScope === 'all' ? true : Boolean(draft.includeDriveRootFiles);
    if (draftScope === 'selected' && draftFolders.size === 0 && !draftRoot) return [];
    const results: TaskOverlapEntry[] = [];
    for (const other of existingTasks) {
      if (draft.id && other.id === draft.id) continue;
      if (other.accountId !== draft.accountId) continue;
      if ((other.taskType || 'gallery') !== 'drive') continue;

      const otherTarget = normalizeLogicalPath(other.targetDir);
      const sameDest = draftTarget !== '' && draftTarget === otherTarget;
      const otherScope: MiCloudDriveScope = other.driveScope === 'selected' ? 'selected' : 'all';
      const otherFolders = new Set((other.selectedDriveFolderIds || []).map(String).filter(Boolean));
      const otherRoot = otherScope === 'all' ? true : Boolean(other.includeDriveRootFiles);

      const labels: string[] = [];
      if (draftScope === 'all' && otherScope === 'all') {
        labels.push('全盘');
      } else if (draftScope === 'all') {
        for (const fid of otherFolders) {
          labels.push(driveFolderNameMap?.[fid] || `文件夹 ${fid.slice(-6)}`);
        }
        if (otherRoot) labels.push('根目录文件');
      } else if (otherScope === 'all') {
        for (const fid of draftFolders) {
          labels.push(driveFolderNameMap?.[fid] || `文件夹 ${fid.slice(-6)}`);
        }
        if (draftRoot) labels.push('根目录文件');
      } else {
        for (const fid of draftFolders) {
          if (otherFolders.has(fid)) {
            labels.push(driveFolderNameMap?.[fid] || `文件夹 ${fid.slice(-6)}`);
          }
        }
        if (draftRoot && otherRoot) labels.push('根目录文件');
      }
      if (labels.length > 0) {
        results.push({
          task: other,
          sameDestLabels: sameDest ? labels : [],
          diffDestLabels: sameDest ? [] : labels,
          overlapCount: labels.length,
        });
      }
    }
    return results;
  }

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
