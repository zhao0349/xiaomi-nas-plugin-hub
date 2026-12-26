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

export interface DirectoryConflictEntry {
  task: MiCloudTaskSummary;
  reason: 'cross_type' | 'cross_account' | 'nested' | 'private_collision';
  detail: string;
  blocking: boolean;
}

export function normalizeLogicalPath(path: string): string {
  const trimmed = String(path || '').trim();
  if (!trimmed) return '';
  const collapsed = trimmed.replace(/\/{2,}/g, '/');
  if (collapsed === '/') return '/';
  return collapsed.replace(/\/+$/, '') || '/';
}

function smbSegmentKey(seg: string): string {
  return seg.normalize('NFC').replace(/[ .]+$/g, '').toLowerCase();
}

function normalizePathKey(path: string): string {
  const norm = normalizeLogicalPath(path).replace(/\\/g, '/');
  if (!norm) return '';
  if (norm === '/') return '/';
  const parts = norm.split('/').filter(Boolean).map(smbSegmentKey);
  return `/${parts.join('/')}`;
}

export function computeIntraTaskPrivateConflict(
  taskType: MiCloudTaskType,
  targetDir: string,
  privateEffectivePath: string,
): string | null {
  const tgt = normalizePathKey(targetDir);
  const priv = normalizePathKey(privateEffectivePath);
  if (!tgt || !priv) return null;
  if (priv === tgt || (priv === '/' && tgt !== '/') || tgt.startsWith(`${priv}/`)) {
    return '私密目录不能与主备份目录相同或位于其上级目录，请更换目录位置或名称';
  }
  if (taskType === 'note') {
    for (const reserved of ['_history', 'todos']) {
      const resPath = normalizePathKey(`${targetDir.replace(/\/+$/, '')}/${reserved}`);
      if (pathsOverlap(priv, resPath)) {
        return `私密笔记目录不能与主目录内的保留目录（${reserved}）重叠，请更换目录位置或名称`;
      }
    }
  }
  return null;
}

export function pathsOverlap(a: string, b: string): boolean {
  const na = normalizePathKey(a);
  const nb = normalizePathKey(b);
  if (!na || !nb) return false;
  if (na === '/' || nb === '/') return true;
  return na === nb || na.startsWith(`${nb}/`) || nb.startsWith(`${na}/`);
}

function isDirectHiddenChild(childPath: string, parentPath: string): boolean {
  const nc = normalizePathKey(childPath);
  const np = normalizePathKey(parentPath);
  if (!nc || !np || nc === np) return false;
  const prefix = np === '/' ? '/' : `${np}/`;
  if (!nc.startsWith(prefix)) return false;
  const rest = nc.slice(prefix.length);
  return rest.length > 0 && !rest.includes('/') && rest.startsWith('.');
}

function taskTypeShortLabel(taskType?: MiCloudTaskType | string): string {
  switch (taskType) {
    case 'recorder':
      return '云录音';
    case 'drive':
      return '云盘';
    case 'note':
      return '云笔记';
    case 'contact':
      return '通讯录';
    case 'sms':
      return '短信';
    case 'calllog':
      return '通话记录';
    case 'gallery':
    default:
      return '云相册';
  }
}

export function computeDirectoryConflicts(
  draft: TaskOverlapDraft,
  existingTasks: MiCloudTaskSummary[],
): DirectoryConflictEntry[] {
  const draftType: MiCloudTaskType = draft.taskType || 'gallery';
  const draftTarget = normalizeLogicalPath(draft.targetDir);
  const draftTargetKey = normalizePathKey(draftTarget);
  const draftPriv =
    (draftType === 'gallery' || draftType === 'note') && draft.includePrivateAlbum
      ? normalizeLogicalPath(draft.privateEffectivePath)
      : '';
  const draftPrivKey = normalizePathKey(draftPriv);
  if (!draftTarget && !draftPriv) return [];

  const results: DirectoryConflictEntry[] = [];
  for (const other of existingTasks) {
    if (draft.id && other.id === draft.id) continue;
    const otherType: MiCloudTaskType = other.taskType || 'gallery';
    const sameAccount = Boolean(draft.accountId) && other.accountId === draft.accountId;
    const sameType = otherType === draftType;
    const otherTarget = normalizeLogicalPath(other.targetDir);
    const otherTargetKey = normalizePathKey(otherTarget);
    const otherPriv =
      ((otherType === 'gallery' && other.includePrivateAlbum) ||
        (otherType === 'note' && other.includePrivateNotes))
        ? normalizeLogicalPath(other.privateEffectivePath)
        : '';
    const otherPrivKey = normalizePathKey(otherPriv);

    let hit: DirectoryConflictEntry | null = null;

    if (draftTarget && otherTarget && pathsOverlap(draftTarget, otherTarget)) {
      const exactSame = draftTargetKey === otherTargetKey;
      if (!sameType) {
        hit = {
          task: other,
          reason: 'cross_type',
          blocking: true,
          detail: exactSame
            ? `与${taskTypeShortLabel(otherType)}任务目录相同`
            : `与${taskTypeShortLabel(otherType)}任务目录存在父子嵌套`,
        };
      } else if (!sameAccount) {
        hit = {
          task: other,
          reason: 'cross_account',
          blocking: false,
          detail: exactSame
            ? '与其他账号任务目录相同'
            : '与其他账号任务目录存在父子嵌套',
        };
      } else if (!exactSame) {
        hit = {
          task: other,
          reason: 'nested',
          blocking: false,
          detail: '与同类型任务目录存在父子嵌套',
        };
      }
    }

    if (!hit && draftPriv && otherPriv && pathsOverlap(draftPriv, otherPriv)) {
      const exactSame = draftPrivKey === otherPrivKey;
      if (!sameType) {
        hit = {
          task: other,
          reason: 'cross_type',
          blocking: true,
          detail: exactSame
            ? `私密目录与${taskTypeShortLabel(otherType)}任务私密目录相同`
            : `私密目录与${taskTypeShortLabel(otherType)}任务私密目录存在父子嵌套`,
        };
      } else if (!sameAccount) {
        hit = {
          task: other,
          reason: 'cross_account',
          blocking: false,
          detail: exactSame
            ? '私密目录与其他账号任务私密目录相同'
            : '私密目录与其他账号任务私密目录存在父子嵌套',
        };
      } else if (!exactSame) {
        hit = {
          task: other,
          reason: 'nested',
          blocking: false,
          detail: '私密目录与同类型任务私密目录存在父子嵌套',
        };
      }
    }

    const allowHiddenChild =
      sameType && sameAccount && Boolean(draftTargetKey) && draftTargetKey === otherTargetKey;

    if (
      !hit &&
      draftTarget &&
      otherPriv &&
      pathsOverlap(draftTarget, otherPriv) &&
      !(allowHiddenChild && isDirectHiddenChild(otherPriv, draftTarget))
    ) {
      hit = {
        task: other,
        reason: 'private_collision',
        blocking: !sameType,
        detail: `目标目录与「${other.name}」的私密目录重叠`,
      };
    }

    if (
      !hit &&
      draftPriv &&
      otherTarget &&
      pathsOverlap(draftPriv, otherTarget) &&
      !(allowHiddenChild && isDirectHiddenChild(draftPriv, otherTarget))
    ) {
      hit = {
        task: other,
        reason: 'private_collision',
        blocking: !sameType,
        detail: `私密目录与「${other.name}」的目标目录重叠`,
      };
    }

    if (hit) results.push(hit);
  }
  return results;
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
  const draftTargetKey = normalizePathKey(draft.targetDir);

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
    const draftPrivKey =
      draftType === 'note' && draft.includePrivateAlbum
        ? normalizePathKey(draft.privateEffectivePath)
        : '';
    const results: TaskOverlapEntry[] = [];
    for (const other of existingTasks) {
      if (draft.id && other.id === draft.id) continue;
      if (other.accountId !== draft.accountId) continue;
      if ((other.taskType || 'gallery') !== draftType) continue;

      const sameDestLabels: string[] = [];
      const diffDestLabels: string[] = [];
      const otherTargetKey = normalizePathKey(other.targetDir);
      if (draftTargetKey !== '' && draftTargetKey === otherTargetKey) {
        sameDestLabels.push(labelMap[draftType]);
      } else {
        diffDestLabels.push(labelMap[draftType]);
      }
      if (draftType === 'note' && draft.includePrivateAlbum && other.includePrivateNotes) {
        const otherPrivKey = normalizePathKey(other.privateEffectivePath);
        if (draftPrivKey !== '' && draftPrivKey === otherPrivKey) {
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

      const otherTargetKey = normalizePathKey(other.targetDir);
      const sameDest = draftTargetKey !== '' && draftTargetKey === otherTargetKey;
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

      const otherTargetKey = normalizePathKey(other.targetDir);
      const sameDest = draftTargetKey !== '' && draftTargetKey === otherTargetKey && draft.dirPreset === other.dirPreset;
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
  const draftPrivatePathKey = normalizePathKey(draft.privateEffectivePath);

  const results: TaskOverlapEntry[] = [];
  for (const other of existingTasks) {
    if (draft.id && other.id === draft.id) continue;
    if (other.accountId !== draft.accountId) continue;
    if ((other.taskType || 'gallery') !== 'gallery') continue;
    if (!mediaFiltersOverlap(draft.mediaFilter, other.mediaFilter)) continue;

    const sameDestLabels: string[] = [];
    const diffDestLabels: string[] = [];
    const otherTargetKey = normalizePathKey(other.targetDir);
    const sameNormalDest = draftTargetKey !== '' && draftTargetKey === otherTargetKey && draft.dirPreset === other.dirPreset;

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
      const otherPrivatePathKey = normalizePathKey(other.privateEffectivePath);
      const privLabel = resolveAlbumLabel('1000', albumNameMap);
      if (draftPrivatePathKey !== '' && draftPrivatePathKey === otherPrivatePathKey) {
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
