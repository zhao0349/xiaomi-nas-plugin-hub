import assert from 'node:assert/strict';
import { test } from 'node:test';
import type { Playback } from './TransportControls';
import {
  resolveLibraryViewState,
  resolveSelectedPlaylist,
  type Playlist,
  type Playlists,
} from './libraryState';
import {
  isTrackRowActive,
  resolveTrackRowState,
  resolveTransportPrimaryState,
} from './trackRowState';

const libraryList = { id: 1, isLibrary: true };
const customListA = { id: 2, isLibrary: false };
const customListB = { id: 3, isLibrary: false };
const track = { id: 101, title: '夜曲（Studio Master）' };

function makePlayback(overrides: Partial<Playback> = {}): Playback {
  return {
    state: 'playing',
    position: 54,
    duration: 248,
    mode: 'loop',
    song: { id: 101, title: '夜曲（Studio Master）', artist: '林深' },
    playlistId: 2,
    playlistName: '客厅晚安歌单',
    ...overrides,
  };
}

test('matches active track by playlistId, library fallback, and absent playlistId', () => {
  const playback = makePlayback({ playlistId: 2 });
  assert.equal(isTrackRowActive(playback, customListA, track), true);
  assert.equal(isTrackRowActive(playback, libraryList, track), true);
  assert.equal(isTrackRowActive(playback, customListB, track), false);
  assert.equal(isTrackRowActive(playback, customListA, { id: 102 }), false);

  const withoutPlaylistId = makePlayback({ playlistId: undefined });
  assert.equal(isTrackRowActive(withoutPlaylistId, customListB, track), true);
});

test('does not match stopped, idle, null, or otherPlayback-only states', () => {
  assert.equal(isTrackRowActive(null, libraryList, track), false);
  assert.equal(isTrackRowActive(undefined, libraryList, track), false);
  assert.equal(isTrackRowActive(makePlayback({ state: 'stopped' }), libraryList, track), false);
  assert.equal(isTrackRowActive(makePlayback({ state: 'idle' }), libraryList, track), false);
  assert.equal(
    isTrackRowActive(
      makePlayback({
        state: 'stopped',
        otherPlayback: { mode: 'cloud', state: 'playing', songTitle: track.title },
      }),
      libraryList,
      track,
    ),
    false,
  );
});

test('resolves playing, paused, and buffering row states and action routing', () => {
  const playingRow = resolveTrackRowState({
    playback: makePlayback({ state: 'playing', playlistId: 2 }),
    list: customListA,
    track,
  });
  assert.equal(playingRow.active, true);
  assert.equal(playingRow.playing, true);
  assert.equal(playingRow.paused, false);
  assert.equal(playingRow.action, 'toggle');
  assert.equal(playingRow.actionIcon, 'pause');
  assert.equal(playingRow.actionLabel, '暂停《夜曲（Studio Master）》');
  assert.equal(playingRow.pendingText, null);

  const pausedRow = resolveTrackRowState({
    playback: makePlayback({ state: 'paused', playlistId: 2 }),
    list: customListA,
    track,
  });
  assert.equal(pausedRow.active, true);
  assert.equal(pausedRow.playing, false);
  assert.equal(pausedRow.paused, true);
  assert.equal(pausedRow.action, 'toggle');
  assert.equal(pausedRow.actionIcon, 'play');
  assert.equal(pausedRow.actionLabel, '继续播放《夜曲（Studio Master）》');

  const bufferingRow = resolveTrackRowState({
    playback: makePlayback({ state: 'buffering', playlistId: 2 }),
    list: customListA,
    track,
  });
  assert.equal(bufferingRow.active, true);
  assert.equal(bufferingRow.buffering, true);
  assert.equal(bufferingRow.playing, false);
  assert.equal(bufferingRow.action, 'wait');
  assert.equal(bufferingRow.disabled, true);
  assert.equal(bufferingRow.actionIcon, 'play');
  assert.equal(bufferingRow.pendingText, '正在缓冲…');
  assert.equal(bufferingRow.actionLabel, '正在缓冲…（夜曲（Studio Master））');

  const otherPlaylistRow = resolveTrackRowState({
    playback: makePlayback({ state: 'playing', playlistId: 2 }),
    list: customListB,
    track,
  });
  assert.equal(otherPlaylistRow.active, false);
  assert.equal(otherPlaylistRow.disabled, false);
  assert.equal(otherPlaylistRow.action, 'play');
  assert.equal(otherPlaylistRow.actionIcon, 'play');
  assert.equal(otherPlaylistRow.actionLabel, '从《夜曲（Studio Master）》开始播放');

  const noToggleRow = resolveTrackRowState({
    playback: makePlayback({ state: 'playing', playlistId: 2 }),
    list: customListA,
    track,
    canToggle: false,
  });
  assert.equal(noToggleRow.active, true);
  assert.equal(noToggleRow.disabled, false);
  assert.equal(noToggleRow.action, 'play');
  assert.equal(noToggleRow.actionIcon, 'play');
  assert.equal(noToggleRow.actionLabel, '从《夜曲（Studio Master）》开始播放');
});

test('keeps track row and transport primary button semantics aligned across playback states', () => {
  const playingPlayback = makePlayback({ state: 'playing', playlistId: 2 });
  const playingRow = resolveTrackRowState({ playback: playingPlayback, list: customListA, track });
  const playingPrimary = resolveTransportPrimaryState({ playback: playingPlayback, pending: null, canStart: true });
  assert.equal(playingRow.action, 'toggle');
  assert.equal(playingPrimary.action, 'toggle');
  assert.equal(playingRow.actionIcon, 'pause');
  assert.equal(playingPrimary.icon, 'pause');
  assert.equal(playingRow.disabled, false);
  assert.equal(playingPrimary.disabled, false);
  assert.equal(playingPrimary.label, '暂停');

  const pausedPlayback = makePlayback({ state: 'paused', playlistId: 2 });
  const pausedRow = resolveTrackRowState({ playback: pausedPlayback, list: customListA, track });
  const pausedPrimary = resolveTransportPrimaryState({ playback: pausedPlayback, pending: null, canStart: true });
  assert.equal(pausedRow.action, 'toggle');
  assert.equal(pausedPrimary.action, 'toggle');
  assert.equal(pausedRow.actionIcon, 'play');
  assert.equal(pausedPrimary.icon, 'play');
  assert.equal(pausedRow.disabled, false);
  assert.equal(pausedPrimary.disabled, false);
  assert.equal(pausedPrimary.label, '继续播放');

  const bufferingPlayback = makePlayback({ state: 'buffering', playlistId: 2 });
  const bufferingRow = resolveTrackRowState({ playback: bufferingPlayback, list: customListA, track });
  const bufferingPrimary = resolveTransportPrimaryState({ playback: bufferingPlayback, pending: null, canStart: true });
  assert.equal(bufferingRow.active, true);
  assert.equal(bufferingRow.buffering, true);
  assert.equal(bufferingPrimary.buffering, true);
  assert.equal(bufferingRow.action, 'wait');
  assert.equal(bufferingPrimary.action, 'wait');
  assert.equal(bufferingRow.disabled, true);
  assert.equal(bufferingPrimary.disabled, true);
  assert.equal(bufferingPrimary.ariaBusy, true);
  assert.equal(bufferingRow.pendingText, '正在缓冲…');
  assert.equal(bufferingPrimary.label, '正在缓冲…');
  assert.equal(bufferingRow.actionIcon, 'play');
  assert.equal(bufferingPrimary.icon, 'play');

  const stoppedPlayback = makePlayback({ state: 'stopped', playlistId: 2 });
  const stoppedRow = resolveTrackRowState({ playback: stoppedPlayback, list: customListA, track });
  const stoppedPrimary = resolveTransportPrimaryState({ playback: stoppedPlayback, pending: null, canStart: true });
  assert.equal(stoppedRow.active, false);
  assert.equal(stoppedRow.action, 'play');
  assert.equal(stoppedPrimary.action, 'start');
  assert.equal(stoppedRow.disabled, false);
  assert.equal(stoppedPrimary.disabled, false);
  assert.equal(stoppedRow.actionIcon, 'play');
  assert.equal(stoppedPrimary.icon, 'play');
  assert.equal(stoppedPrimary.label, '播放');
});

test('resolves pending play and pending toggle states cleanly', () => {
  const pendingPause = resolveTrackRowState({
    playback: makePlayback({ state: 'playing', playlistId: 2 }),
    list: customListA,
    track,
    toggling: true,
  });
  assert.equal(pendingPause.pendingToggle, true);
  assert.equal(pendingPause.pendingText, '正在暂停…');

  const pendingResume = resolveTrackRowState({
    playback: makePlayback({ state: 'paused', playlistId: 2 }),
    list: customListA,
    track,
    toggling: true,
  });
  assert.equal(pendingResume.pendingToggle, true);
  assert.equal(pendingResume.pendingText, '正在继续播放…');

  const inactiveDuringToggle = resolveTrackRowState({
    playback: makePlayback({ state: 'playing', playlistId: 2 }),
    list: customListA,
    track: { id: 102, title: '晨光微露' },
    toggling: true,
  });
  assert.equal(inactiveDuringToggle.pendingToggle, false);
  assert.equal(inactiveDuringToggle.pendingText, null);

  const pendingPlay = resolveTrackRowState({
    playback: makePlayback({ state: 'stopped' }),
    list: customListA,
    track,
    starting: { playlistId: 2, songId: 101 },
  });
  assert.equal(pendingPlay.pendingPlay, true);
  assert.equal(pendingPlay.pendingText, '正在点播…');
});

test('coexists with empty, loading, and error library states without enabling invalid start', () => {
  const canStartFrom = (list: Playlist | undefined) => Boolean(list?.count);
  const emptyData: Playlists = { libraryId: null, playlists: [] };
  const emptySelected = resolveSelectedPlaylist(emptyData, null);
  assert.equal(emptySelected, undefined);
  assert.equal(resolveLibraryViewState(emptyData, emptySelected, ''), 'empty');

  const stoppedInEmpty = resolveTransportPrimaryState({
    playback: makePlayback({ state: 'stopped' }),
    pending: null,
    canStart: canStartFrom(emptySelected),
  });
  assert.equal(stoppedInEmpty.action, 'start');
  assert.equal(stoppedInEmpty.disabled, true);

  const playingInEmpty = resolveTransportPrimaryState({
    playback: makePlayback({ state: 'playing' }),
    pending: null,
    canStart: canStartFrom(emptySelected),
  });
  assert.equal(playingInEmpty.action, 'toggle');
  assert.equal(playingInEmpty.disabled, false);
  assert.equal(playingInEmpty.icon, 'pause');

  const bufferingInEmpty = resolveTransportPrimaryState({
    playback: makePlayback({ state: 'buffering' }),
    pending: null,
    canStart: canStartFrom(emptySelected),
  });
  assert.equal(bufferingInEmpty.action, 'wait');
  assert.equal(bufferingInEmpty.disabled, true);
  assert.equal(bufferingInEmpty.ariaBusy, true);

  const loadingSelected = resolveSelectedPlaylist(null, null);
  assert.equal(resolveLibraryViewState(null, loadingSelected, ''), 'loading');
  assert.equal(resolveLibraryViewState(null, loadingSelected, '读取曲库失败'), 'error');

  const stoppedOnError = resolveTransportPrimaryState({
    playback: null,
    pending: null,
    canStart: canStartFrom(loadingSelected),
  });
  assert.equal(stoppedOnError.action, 'start');
  assert.equal(stoppedOnError.disabled, true);
});

test('coexists with unselected custom-only playlists when libraryId is null', () => {
  const customA: Playlist = { id: 2, name: '客厅晚安歌单', count: 3, isLibrary: false };
  const customB: Playlist = { id: 3, name: '清晨通勤', count: 2, isLibrary: false };
  const customOnlyData: Playlists = { libraryId: null, playlists: [customA, customB] };

  const selected = resolveSelectedPlaylist(customOnlyData, null);
  assert.equal(selected?.id, customA.id);
  assert.equal(resolveLibraryViewState(customOnlyData, selected, ''), 'populated');

  const matchingRow = resolveTrackRowState({
    playback: makePlayback({ state: 'playing', playlistId: customA.id }),
    list: selected!,
    track,
  });
  assert.equal(matchingRow.active, true);
  assert.equal(matchingRow.action, 'toggle');
  assert.equal(matchingRow.actionIcon, 'pause');

  const otherPlaylistPlaybackRow = resolveTrackRowState({
    playback: makePlayback({ state: 'playing', playlistId: customB.id }),
    list: selected!,
    track,
  });
  assert.equal(otherPlaylistPlaybackRow.active, false);
  assert.equal(otherPlaylistPlaybackRow.action, 'play');
  assert.equal(otherPlaylistPlaybackRow.actionIcon, 'play');

  const bufferingRow = resolveTrackRowState({
    playback: makePlayback({ state: 'buffering', playlistId: customA.id }),
    list: selected!,
    track,
  });
  assert.equal(bufferingRow.active, true);
  assert.equal(bufferingRow.buffering, true);
  assert.equal(bufferingRow.action, 'wait');
  assert.equal(bufferingRow.disabled, true);
});
