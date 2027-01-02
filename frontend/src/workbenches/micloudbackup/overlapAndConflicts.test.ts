import assert from 'node:assert/strict';
import test from 'node:test';
import { isPrivateDirectoryNotEmptyMessage } from './TaskModal.tsx';
import {
  computeDirectoryConflicts,
  computeIntraTaskPrivateConflict,
  computeTaskOverlaps,
  formatOverlapLabelPreview,
  normalizeLogicalPath,
  pathsOverlap,
} from './overlap.ts';
import {
  dirPresetLabel,
  formatRecorderCategoriesSummary,
  recorderCategoryLabel,
  taskTypeLabel,
  type MiCloudTaskSummary,
} from './types.ts';

test('MiCloud non-empty directory errors use the leading label, not the user path', () => {
  for (const label of ['私密目录', '私密相册目录', '私密笔记目录']) {
    assert.equal(isPrivateDirectoryNotEmptyMessage(`${label}非空，须选择空目录：/normal`), true);
    assert.equal(isPrivateDirectoryNotEmptyMessage(`目标目录非空，须选择空目录：/nas/${label}`), false);
  }
});

test('MiCloudBackup task overlap detection distinguishes same vs different destinations', () => {
  assert.equal(normalizeLogicalPath('/nas/pool0/u10001/data/Mi///'), '/nas/pool0/u10001/data/Mi');
  assert.equal(normalizeLogicalPath('/nas/pool0//u10001///data/Mi///'), '/nas/pool0/u10001/data/Mi');
  assert.equal(formatOverlapLabelPreview(['相机', '屏幕截图', '下载', '微信'], 2), '相机、屏幕截图 等 4 个相册');

  const baseTask: MiCloudTaskSummary = {
    id: 'task_a',
    name: '单相册任务',
    accountId: 'acct_1',
    accountLabel: '主账号',
    taskType: 'gallery',
    targetDir: '/nas/pool0/u10001/data/Mi',
    selectedAlbumIds: ['1', '2'],
    selectedSharedAlbumIds: ['sh_1'],
    includePrivateAlbum: true,
    privateParentPath: '/nas/pool0/u10001/data/Mi',
    privateFolderName: '私密',
    privateHideDot: true,
    privateEffectivePath: '/nas/pool0/u10001/data/Mi/.私密',
    dirPreset: 'album_flat',
    schedule: 'daily',
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    enabled: true,
    syncedCount: 10,
    failedCount: 0,
    lastRunAt: null,
    lastRunStatus: 'succeeded',
    lastRunMessage: '',
    runtimeState: 'idle',
    progress: null,
  };
  const otherAcctTask: MiCloudTaskSummary = { ...baseTask, id: 'task_other_acct', accountId: 'acct_2' };

  // Same destination overlap (with duplicate and trailing slash normalization)
  const same = computeTaskOverlaps(
    {
      accountId: 'acct_1',
      targetDir: '/nas/pool0//u10001/data/Mi/',
      dirPreset: 'album_flat',
      selectedAlbumIds: ['1', '3'],
      selectedSharedAlbumIds: ['sh_1'],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/Mi/.私密/',
    },
    [baseTask, otherAcctTask],
    { sh_1: '家庭共享' },
  );
  assert.equal(same.length, 1);
  assert.equal(same[0].task.id, 'task_a');
  assert.deepEqual(same[0].sameDestLabels, ['相机', '家庭共享（共享）', '私密相册']);
  assert.deepEqual(same[0].diffDestLabels, []);

  // Different dirPreset / private path -> diffDestLabels
  const diff = computeTaskOverlaps(
    {
      accountId: 'acct_1',
      targetDir: '/nas/pool0/u10001/data/Mi',
      dirPreset: 'album_ym',
      selectedAlbumIds: ['1'],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/Other/.私密',
    },
    [baseTask],
  );
  assert.equal(diff.length, 1);
  assert.deepEqual(diff[0].sameDestLabels, []);
  assert.deepEqual(diff[0].diffDestLabels, ['相机', '私密相册']);

  // Editing self must not trigger overlap warning
  const selfOnly = computeTaskOverlaps(
    {
      id: 'task_a',
      accountId: 'acct_1',
      targetDir: '/nas/pool0/u10001/data/Mi',
      dirPreset: 'album_flat',
      selectedAlbumIds: ['1', '2'],
      selectedSharedAlbumIds: ['sh_1'],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/Mi/.私密',
    },
    [baseTask],
  );
  assert.equal(selfOnly.length, 0);

  // Disjoint mediaFilter (image vs video) must NOT trigger overlap warning
  const imgOnlyTask: MiCloudTaskSummary = { ...baseTask, id: 'task_img', mediaFilter: 'image' };
  const disjointVid = computeTaskOverlaps(
    {
      accountId: 'acct_1',
      targetDir: '/nas/pool0/u10001/data/Mi',
      dirPreset: 'album_flat',
      mediaFilter: 'video',
      selectedAlbumIds: ['1'],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [imgOnlyTask],
  );
  assert.equal(disjointVid.length, 0);

  // Overlapping mediaFilter (image vs all) and new preset ym_album mismatch
  const overlapAll = computeTaskOverlaps(
    {
      accountId: 'acct_1',
      targetDir: '/nas/pool0/u10001/data/Mi',
      dirPreset: 'ym_album',
      mediaFilter: 'all',
      selectedAlbumIds: ['1'],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [imgOnlyTask],
  );
  assert.equal(overlapAll.length, 1);
  assert.deepEqual(overlapAll[0].diffDestLabels, ['相机']);
});


test('MiCloudBackup recorder labels, presets, and overlap isolation', () => {
  assert.equal(taskTypeLabel('gallery'), '云相册');
  assert.equal(taskTypeLabel('recorder'), '云录音');
  assert.equal(recorderCategoryLabel('recorder'), '普通录音');
  assert.equal(recorderCategoryLabel('phonecall'), '通话录音');
  assert.equal(recorderCategoryLabel('fm'), 'FM 录音');
  assert.equal(recorderCategoryLabel('app'), '应用录音');
  assert.equal(formatRecorderCategoriesSummary(['recorder', 'phonecall', 'fm', 'app']), '全部 4 类（普通 / 通话 / FM / 应用）');
  assert.equal(formatRecorderCategoriesSummary(['phonecall', 'app']), '通话录音、应用录音');
  assert.equal(dirPresetLabel('category_ym'), '分类 / 年-月 / 文件名');
  assert.equal(dirPresetLabel('category_flat'), '分类 / 文件名');
  assert.equal(dirPresetLabel('ym_category'), '年-月 / 分类 / 文件名');
  assert.equal(dirPresetLabel('ym_flat'), '年 / 月 / 文件名');
  assert.equal(dirPresetLabel('ym_flat', 'gallery'), '年 / 月 / 文件名');
  assert.equal(dirPresetLabel('ym_flat', 'recorder'), '年-月 / 文件名');
  assert.equal(dirPresetLabel('flat'), '平铺目录');

  const galleryTask: MiCloudTaskSummary = {
    id: 'g1',
    name: '相册',
    accountId: 'a1',
    accountLabel: '账号1',
    taskType: 'gallery',
    targetDir: '/nas/pool0/u10001/data/Mi',
    selectedAlbumIds: ['1'],
    selectedSharedAlbumIds: [],
    includePrivateAlbum: false,
    privateParentPath: '',
    privateFolderName: '',
    privateHideDot: true,
    privateEffectivePath: '',
    dirPreset: 'flat',
    schedule: 'manual',
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    enabled: true,
    syncedCount: 0,
    failedCount: 0,
    lastRunAt: null,
    lastRunStatus: '',
    lastRunMessage: '',
    runtimeState: 'idle',
    progress: null,
  };
  const recTaskSame: MiCloudTaskSummary = {
    ...galleryTask,
    id: 'r1',
    name: '录音A',
    taskType: 'recorder',
    selectedAlbumIds: [],
    selectedCategories: ['phonecall', 'app'],
    dirPreset: 'category_ym',
  };
  const recTaskDiff: MiCloudTaskSummary = {
    ...recTaskSame,
    id: 'r2',
    name: '录音B',
    dirPreset: 'flat',
    selectedCategories: ['phonecall', 'fm'],
  };
  assert.equal(
    computeTaskOverlaps(
      {
        taskType: 'recorder',
        accountId: 'a1',
        targetDir: '/nas/pool0/u10001/data/Mi',
        dirPreset: 'category_ym',
        selectedAlbumIds: [],
        selectedSharedAlbumIds: [],
        selectedCategories: ['phonecall'],
        includePrivateAlbum: false,
        privateEffectivePath: '',
      },
      [galleryTask, recTaskSame, recTaskDiff],
    ).length,
    2,
  );
  const overlaps = computeTaskOverlaps(
    {
      taskType: 'recorder',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/Mi',
      dirPreset: 'category_ym',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      selectedCategories: ['phonecall', 'app'],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [galleryTask, recTaskSame, recTaskDiff],
  );
  assert.deepEqual(overlaps.find((o) => o.task.id === 'r1')?.sameDestLabels, ['通话录音', '应用录音']);
  assert.deepEqual(overlaps.find((o) => o.task.id === 'r2')?.diffDestLabels, ['通话录音']);
  assert.equal(overlaps.some((o) => o.task.id === 'g1'), false);
  assert.equal(
    formatOverlapLabelPreview(['普通录音', '通话录音', 'FM 录音', '应用录音'], 3, '个分类'),
    '普通录音、通话录音、FM 录音 等 4 个分类',
  );
});

test('MiCloudBackup directory conflict checks cover cross-type, nesting, case-insensitivity and private paths', () => {
  assert.equal(pathsOverlap('/nas/pool0/u10001/data/Notes', '/nas/pool0/u10001/data/notes/todos'), true);
  assert.equal(pathsOverlap('/nas/pool0/u10001/data/notes', '/nas/pool0/u10001/data/notes2'), false);

  const noteTask: MiCloudTaskSummary = {
    id: 'n1',
    name: '云笔记主任务',
    accountId: 'a1',
    accountLabel: '账号1',
    taskType: 'note',
    targetDir: '/nas/pool0/u10001/data/Notes',
    selectedAlbumIds: [],
    selectedSharedAlbumIds: [],
    includePrivateAlbum: false,
    includePrivateNotes: true,
    privateParentPath: '/nas/pool0/u10001/data/Notes',
    privateFolderName: '私密笔记',
    privateHideDot: true,
    privateEffectivePath: '/nas/pool0/u10001/data/Notes/.私密笔记',
    dirPreset: 'album_flat',
    schedule: 'manual',
    dailyTime: '03:00',
    speedLimitKBps: 0,
    exifBackfillJpeg: false,
    enabled: true,
    syncedCount: 0,
    failedCount: 0,
    lastRunAt: null,
    lastRunStatus: '',
    lastRunMessage: '',
    runtimeState: 'idle',
    progress: null,
  };
  const galleryTask: MiCloudTaskSummary = {
    ...noteTask,
    id: 'g1',
    name: '相册任务',
    taskType: 'gallery',
    targetDir: '/nas/pool0/u10001/data/Photos',
    selectedAlbumIds: ['1'],
    includePrivateAlbum: true,
    includePrivateNotes: false,
    privateEffectivePath: '/nas/pool0/u10001/data/Photos/.私密',
  };

  // Editing self with its own hidden dot-private folder under targetDir must NOT conflict
  const selfConflicts = computeDirectoryConflicts(
    {
      id: 'n1',
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/Notes',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/Notes/.私密笔记',
    },
    [noteTask, galleryTask],
  );
  assert.equal(selfConflicts.length, 0);

  // Cross-type + case-insensitive nested directory conflict is caught
  const cross = computeDirectoryConflicts(
    {
      taskType: 'contact',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/notes/contacts',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [noteTask, galleryTask],
  );
  assert.equal(cross.length, 1);
  assert.equal(cross[0].task.id, 'n1');
  assert.equal(cross[0].reason, 'cross_type');

  // Private path collision across types (note private -> gallery private) is caught
  const privCollide = computeDirectoryConflicts(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/OtherNotes',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/photos/.私密',
    },
    [noteTask, galleryTask],
  );
  assert.equal(privCollide.length, 1);
  assert.equal(privCollide[0].task.id, 'g1');
  assert.equal(privCollide[0].reason, 'cross_type');

  // Same-type case-insensitive overlap is classified as sameDestLabels
  const caseSame = computeTaskOverlaps(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/notes',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [noteTask],
  );
  assert.deepEqual(caseSame[0]?.sameDestLabels, ['云笔记']);

  // Cross-type direct hidden child of another task's targetDir must NOT be exempted
  const gSharedPriv: MiCloudTaskSummary = {
    ...galleryTask,
    id: 'g_shared',
    privateEffectivePath: '/nas/pool0/u10001/data/Shared/.私密相册',
  };
  const crossHidden1 = computeDirectoryConflicts(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/Shared',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [gSharedPriv],
  );
  assert.equal(crossHidden1.length, 1);
  assert.equal(crossHidden1[0].reason, 'private_collision');

  const crossHidden2 = computeDirectoryConflicts(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/OtherNotes',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: true,
      privateEffectivePath: '/nas/pool0/u10001/data/Photos/.私密笔记',
    },
    [galleryTask],
  );
  assert.equal(crossHidden2.length, 1);
  assert.equal(crossHidden2[0].reason, 'private_collision');
  assert.equal(crossHidden2[0].blocking, true);
  assert.equal(crossHidden1[0].blocking, true);
  assert.equal(cross[0].blocking, true);
  assert.equal(privCollide[0].blocking, true);

  // Same-type nested & exact-same conflicts are now blocking under unified exclusivity
  const sameNested = computeDirectoryConflicts(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/Notes/sub',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [noteTask],
  );
  assert.equal(sameNested.length, 1);
  assert.equal(sameNested[0].blocking, true);

  const sameExact = computeDirectoryConflicts(
    {
      taskType: 'note',
      accountId: 'a1',
      targetDir: '/nas/pool0/u10001/data/Notes',
      dirPreset: 'album_flat',
      selectedAlbumIds: [],
      selectedSharedAlbumIds: [],
      includePrivateAlbum: false,
      privateEffectivePath: '',
    },
    [noteTask],
  );
  assert.equal(sameExact.length, 1);
  assert.equal(sameExact[0].reason, 'same_type');
  assert.equal(sameExact[0].blocking, true);

  // NFC, casefold (ß/SS), & trailing dot/space SMB path equivalence + intra-task private checks
  assert.equal(pathsOverlap('/nas/pool0/u10001/data/Café ', '/nas/pool0/u10001/data/Cafe\u0301/sub'), true);
  assert.equal(pathsOverlap('/nas/pool0/u10001/data/Straße', '/nas/pool0/u10001/data/STRASSE/sub'), true);
  assert.ok(computeIntraTaskPrivateConflict('note', '/nas/pool0/u10001/data/Notes', '/nas/pool0/u10001/data/Notes'));
  assert.ok(computeIntraTaskPrivateConflict('note', '/nas/pool0/u10001/data/Notes', '/nas/pool0/u10001/data/Notes/todos'));
  assert.ok(computeIntraTaskPrivateConflict('note', '/nas/pool0/u10001/data/Notes', '/nas/pool0/u10001/data/Notes/_history'));
  assert.equal(computeIntraTaskPrivateConflict('note', '/nas/pool0/u10001/data/Notes', '/nas/pool0/u10001/data/Notes/.私密'), null);
});
