import { useCallback, useEffect, useRef, useState } from 'react';
import { mcbGet } from './client';
import { FALLBACK_RECORDER_CATEGORY_ITEMS, type AlbumsResp } from './taskModalOptions';
import type {
  MiCloudAlbumItem,
  MiCloudDriveFolderItem,
  MiCloudDriveFoldersResp,
  MiCloudNoteSummaryResp,
  MiCloudPrivateAlbumSummary,
  MiCloudRecorderCategoryItem,
  MiCloudRecorderSummaryResp,
  MiCloudTaskType,
} from './types';

export function useTaskModalLoaders(
  isOpen: boolean,
  accountId: string,
  taskType: MiCloudTaskType,
) {
  const [albums, setAlbums] = useState<MiCloudAlbumItem[]>([]);
  const [privateAlbumInfo, setPrivateAlbumInfo] = useState<MiCloudPrivateAlbumSummary | null>(null);
  const [albumsLoading, setAlbumsLoading] = useState(false);
  const [albumsError, setAlbumsError] = useState('');
  const [hideEmpty, setHideEmpty] = useState(true);
  const [albumSearch, setAlbumSearch] = useState('');
  const [recorderCategories, setRecorderCategories] = useState<MiCloudRecorderCategoryItem[]>(FALLBACK_RECORDER_CATEGORY_ITEMS);
  const [recorderTotalCount, setRecorderTotalCount] = useState<number | null>(null);
  const [recorderLoading, setRecorderLoading] = useState(false);
  const [recorderError, setRecorderError] = useState('');
  const [driveFolders, setDriveFolders] = useState<MiCloudDriveFolderItem[]>([]);
  const [driveRootFileCount, setDriveRootFileCount] = useState<number | null>(null);
  const [driveFoldersLoading, setDriveFoldersLoading] = useState(false);
  const [driveFoldersError, setDriveFoldersError] = useState('');
  const [driveFolderSearch, setDriveFolderSearch] = useState('');
  const [noteSummary, setNoteSummary] = useState<MiCloudNoteSummaryResp | null>(null);
  const [noteSummaryLoading, setNoteSummaryLoading] = useState(false);
  const [noteSummaryError, setNoteSummaryError] = useState('');

  const albumsReqSeqRef = useRef(0);
  const recorderReqSeqRef = useRef(0);
  const driveReqSeqRef = useRef(0);
  const noteReqSeqRef = useRef(0);

  const resetLoaders = useCallback(() => {
    albumsReqSeqRef.current += 1;
    recorderReqSeqRef.current += 1;
    driveReqSeqRef.current += 1;
    noteReqSeqRef.current += 1;
    setAlbumsError('');
    setAlbumSearch('');
    setRecorderError('');
    setRecorderCategories(FALLBACK_RECORDER_CATEGORY_ITEMS);
    setRecorderTotalCount(null);
    setDriveFolders([]);
    setDriveRootFileCount(null);
    setDriveFoldersError('');
    setDriveFolderSearch('');
    setNoteSummary(null);
    setNoteSummaryError('');
  }, []);

  const loadAlbums = useCallback(async (aid: string, refresh: boolean) => {
    const seq = ++albumsReqSeqRef.current;
    if (!aid) {
      setAlbums([]);
      setPrivateAlbumInfo(null);
      setAlbumsLoading(false);
      return;
    }
    setAlbumsLoading(true);
    setAlbumsError('');
    try {
      const resp = await mcbGet<AlbumsResp>(
        `accounts/albums?accountId=${encodeURIComponent(aid)}&refresh=${refresh ? '1' : '0'}`,
      );
      if (albumsReqSeqRef.current !== seq) return;
      setAlbums((resp.albums || []).filter((a) => a.albumId !== '1000'));
      setPrivateAlbumInfo(resp.privateAlbum || null);
    } catch (e) {
      if (albumsReqSeqRef.current !== seq) return;
      setAlbumsError(e instanceof Error ? e.message : '读取云相册列表失败');
    } finally {
      if (albumsReqSeqRef.current === seq) {
        setAlbumsLoading(false);
      }
    }
  }, []);

  const loadRecorderSummary = useCallback(async (aid: string, refresh: boolean) => {
    const seq = ++recorderReqSeqRef.current;
    if (!aid) {
      setRecorderCategories(FALLBACK_RECORDER_CATEGORY_ITEMS);
      setRecorderTotalCount(null);
      setRecorderLoading(false);
      return;
    }
    if (!refresh) {
      setRecorderCategories(FALLBACK_RECORDER_CATEGORY_ITEMS);
      setRecorderTotalCount(null);
    }
    setRecorderLoading(true);
    setRecorderError('');
    try {
      const resp = await mcbGet<MiCloudRecorderSummaryResp>(
        `accounts/recorder-summary?accountId=${encodeURIComponent(aid)}&refresh=${refresh ? '1' : '0'}`,
      );
      if (recorderReqSeqRef.current !== seq) return;
      setRecorderCategories(
        resp.categories && resp.categories.length > 0 ? resp.categories : FALLBACK_RECORDER_CATEGORY_ITEMS,
      );
      setRecorderTotalCount(typeof resp.totalCount === 'number' ? resp.totalCount : null);
    } catch (e) {
      if (recorderReqSeqRef.current !== seq) return;
      setRecorderCategories(FALLBACK_RECORDER_CATEGORY_ITEMS);
      setRecorderTotalCount(null);
      setRecorderError(e instanceof Error ? e.message : '读取云录音分类统计失败');
    } finally {
      if (recorderReqSeqRef.current === seq) {
        setRecorderLoading(false);
      }
    }
  }, []);

  const loadDriveFolders = useCallback(async (aid: string, refresh: boolean) => {
    const seq = ++driveReqSeqRef.current;
    if (!aid) {
      setDriveFolders([]);
      setDriveRootFileCount(null);
      setDriveFoldersLoading(false);
      return;
    }
    if (!refresh) {
      setDriveFolders([]);
      setDriveRootFileCount(null);
    }
    setDriveFoldersLoading(true);
    setDriveFoldersError('');
    try {
      const resp = await mcbGet<MiCloudDriveFoldersResp>(
        `accounts/drive-folders?accountId=${encodeURIComponent(aid)}&refresh=${refresh ? '1' : '0'}`,
      );
      if (driveReqSeqRef.current !== seq) return;
      setDriveFolders(resp.folders || []);
      setDriveRootFileCount(typeof resp.rootFileCount === 'number' ? resp.rootFileCount : null);
    } catch (e) {
      if (driveReqSeqRef.current !== seq) return;
      setDriveFolders([]);
      setDriveRootFileCount(null);
      setDriveFoldersError(e instanceof Error ? e.message : '读取云盘顶层文件夹失败');
    } finally {
      if (driveReqSeqRef.current === seq) {
        setDriveFoldersLoading(false);
      }
    }
  }, []);

  const loadNoteSummary = useCallback(async (aid: string, refresh: boolean) => {
    const seq = ++noteReqSeqRef.current;
    if (!aid) {
      setNoteSummary(null);
      setNoteSummaryLoading(false);
      return;
    }
    if (!refresh) setNoteSummary(null);
    setNoteSummaryLoading(true);
    setNoteSummaryError('');
    try {
      const resp = await mcbGet<MiCloudNoteSummaryResp>(
        `accounts/note-summary?accountId=${encodeURIComponent(aid)}&refresh=${refresh ? '1' : '0'}`,
      );
      if (noteReqSeqRef.current !== seq) return;
      setNoteSummary(resp);
    } catch (e) {
      if (noteReqSeqRef.current !== seq) return;
      setNoteSummary(null);
      setNoteSummaryError(e instanceof Error ? e.message : '读取云笔记统计失败');
    } finally {
      if (noteReqSeqRef.current === seq) {
        setNoteSummaryLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    if (!isOpen || !accountId) return;
    if (taskType === 'recorder') {
      void loadRecorderSummary(accountId, false);
    } else if (taskType === 'drive') {
      void loadDriveFolders(accountId, false);
    } else if (taskType === 'note') {
      void loadNoteSummary(accountId, false);
    } else if (taskType === 'gallery') {
      void loadAlbums(accountId, false);
    }
  }, [isOpen, accountId, taskType, loadAlbums, loadRecorderSummary, loadDriveFolders, loadNoteSummary]);

  return {
    albums,
    privateAlbumInfo,
    albumsLoading,
    albumsError,
    hideEmpty,
    setHideEmpty,
    albumSearch,
    setAlbumSearch,
    recorderCategories,
    recorderTotalCount,
    recorderLoading,
    recorderError,
    driveFolders,
    driveRootFileCount,
    driveFoldersLoading,
    driveFoldersError,
    driveFolderSearch,
    setDriveFolderSearch,
    noteSummary,
    noteSummaryLoading,
    noteSummaryError,
    loadAlbums,
    loadRecorderSummary,
    loadDriveFolders,
    loadNoteSummary,
    resetLoaders,
    setRecorderCategories,
    setRecorderTotalCount,
    setRecorderError,
    setDriveFolders,
    setDriveRootFileCount,
    setDriveFoldersError,
    setNoteSummary,
    setNoteSummaryError,
  };
}
