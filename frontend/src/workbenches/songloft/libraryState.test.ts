import assert from 'node:assert/strict';
import { test } from 'node:test';
import {
  resolveLibraryViewState,
  resolveSelectedPlaylist,
  type Playlist,
  type Playlists,
} from './libraryState';

const libraryPlaylist: Playlist = { id: 1, name: '曲库', count: 12, isLibrary: true };
const customPlaylist: Playlist = { id: 2, name: '夜跑歌单', count: 4, isLibrary: false };
const anotherCustomPlaylist: Playlist = { id: 3, name: '收藏', count: 0, isLibrary: false };

test('resolveLibraryViewState distinguishes loading, error, empty, and populated states', () => {
  assert.equal(resolveLibraryViewState(null, undefined, ''), 'loading');
  assert.equal(resolveLibraryViewState(null, undefined, '读取失败'), 'error');

  const emptyData: Playlists = { playlists: [] };
  assert.equal(resolveLibraryViewState(emptyData, undefined, ''), 'empty');
  assert.equal(resolveLibraryViewState(emptyData, undefined, '刷新失败'), 'empty');

  const populatedWithoutLibrary: Playlists = { playlists: [customPlaylist] };
  const selected = resolveSelectedPlaylist(populatedWithoutLibrary, null);
  assert.equal(selected?.id, customPlaylist.id);
  assert.equal(resolveLibraryViewState(populatedWithoutLibrary, selected, ''), 'populated');
  assert.equal(resolveLibraryViewState(populatedWithoutLibrary, selected, '刷新失败'), 'populated');
});

test('resolveSelectedPlaylist prefers explicit id, then library, then first playlist', () => {
  assert.equal(resolveSelectedPlaylist(null, null), undefined);
  assert.equal(resolveSelectedPlaylist({ playlists: [] }, null), undefined);
  assert.equal(resolveSelectedPlaylist({ libraryId: null, playlists: [] }, 2), undefined);

  const withLibrary: Playlists = { libraryId: 1, playlists: [customPlaylist, libraryPlaylist] };
  assert.equal(resolveSelectedPlaylist(withLibrary, 2)?.id, 2);
  assert.equal(resolveSelectedPlaylist(withLibrary, null)?.id, 1);
  assert.equal(resolveSelectedPlaylist(withLibrary, 999)?.id, 1);

  const withoutLibrary: Playlists = { playlists: [customPlaylist, anotherCustomPlaylist] };
  assert.equal(resolveSelectedPlaylist(withoutLibrary, null)?.id, 2);
  assert.equal(resolveSelectedPlaylist(withoutLibrary, 999)?.id, 2);
  assert.equal(resolveSelectedPlaylist(withoutLibrary, 3)?.id, 3);
});
