import { useEffect, useRef, useState } from 'react';
import { loadPlaybackClip, playbackLeadSeconds, releasePlaybackClip, seekInPlaybackClip, type NvrPlaybackClip } from '../lib/nvrContinuousPlayback';
import { playbackSecondsToWallTime } from '../lib/nvrState';
import type { NvrVideoPlayerHandle, NvrVideoPlayerStatus } from '../lib/nvrPlayer';
import type { WorkbenchRuntimeContext } from '../../../../frontend/src/lib/workbenchClient';

type Pending = { request: AbortController; after: NvrPlaybackClip | null };

/** Keep one mounted playback video element while prefetching only the next server job. */
export function useNvrPlaybackQueue(ctx: WorkbenchRuntimeContext | null, cameraId: string, mediaBase: string | undefined,
  ensureSession: (force?: boolean) => Promise<boolean>, initialMs: number) {
  const [activeClip, setActiveClip] = useState<NvrPlaybackClip | null>(null);
  const activeClipRef = useRef<NvrPlaybackClip | null>(null);
  const prefetchedRef = useRef<NvrPlaybackClip | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const playerRef = useRef<NvrVideoPlayerHandle | null>(null);
  const pending = useRef<Pending | null>(null);
  const ended = useRef(false);
  const noNext = useRef(false);
  const nextError = useRef('');
  const [timeMs, setTimeMs] = useState(initialMs);
  const cursor = useRef(initialMs);
  const [playing, setPlaying] = useState(false);
  const intent = useRef(false);
  const [rate, setRateState] = useState(1);
  const [muted, setMutedState] = useState(false);
  const mutedRef = useRef(false);
  const [notice, setNotice] = useState('');
  const [loading, setLoading] = useState(false);
  const [playerStatus, setPlayerStatus] = useState<NvrVideoPlayerStatus>('idle');
  const [statusDetail, setStatusDetail] = useState('');

  function updateTime(ms: number) {
    cursor.current = ms;
    setTimeMs(ms);
  }
  function changeIntent(next: boolean) {
    intent.current = next;
    setPlaying(next);
  }
  function setMuted(next: boolean) {
    mutedRef.current = next;
    setMutedState(next);
  }
  function handlePlayerStatus(status: NvrVideoPlayerStatus, detail = '') {
    setPlayerStatus(status);
    setStatusDetail(detail);
  }
  function setQueueClips(nextActive: NvrPlaybackClip | null, nextPrefetched: NvrPlaybackClip | null) {
    const keptIds = new Set<string>();
    if (nextActive) keptIds.add(nextActive.jobId);
    if (nextPrefetched) keptIds.add(nextPrefetched.jobId);
    if (ctx) {
      for (const old of [activeClipRef.current, prefetchedRef.current]) {
        if (old && !keptIds.has(old.jobId)) releasePlaybackClip(ctx, old.jobId);
      }
    }
    activeClipRef.current = nextActive;
    prefetchedRef.current = nextPrefetched;
    setActiveClip(nextActive);
  }
  function cancelPending() {
    pending.current?.request.abort();
    pending.current = null;
  }
  function clearTail() {
    cancelPending();
    ended.current = false;
    noNext.current = false;
    nextError.current = '';
  }
  function promote(next: NvrPlaybackClip) {
    ended.current = false;
    noNext.current = false;
    nextError.current = '';
    setQueueClips(next, null);
    updateTime(next.startMs);
    setLoading(false);
    setNotice('');
    handlePlayerStatus(intent.current ? 'connecting' : 'idle', intent.current ? '正在切换下一段录像…' : '');
  }
  async function load(ms: number, after: NvrPlaybackClip | null, ceilingMs?: number, speed = rate) {
    if (!ctx) return;
    const request = new AbortController();
    pending.current = { request, after };
    try {
      if (!await ensureSession(false)) throw new Error('媒体授权已失效，请重新打开工作台');
      if (request.signal.aborted) return;
      const clip = await loadPlaybackClip(ctx, cameraId, mediaBase, ms, speed, request.signal, ceilingMs, !!after);
      if (request.signal.aborted) {
        if (clip) releasePlaybackClip(ctx, clip.jobId);
        return;
      }
      if (!clip) {
        noNext.current = true;
        if (!after || ended.current) {
          changeIntent(false);
          handlePlayerStatus('idle');
          setNotice(ceilingMs !== undefined ? '当天没有可回看的录像' : '已到达最后一段录像');
        }
      } else if (!after || ended.current) {
        promote(clip);
      } else {
        setQueueClips(activeClipRef.current, clip);
      }
    } catch (err) {
      if (request.signal.aborted) return;
      const message = err instanceof Error ? err.message : '准备回看失败';
      if (!after || ended.current) {
        changeIntent(false);
        handlePlayerStatus('error', message);
        setNotice(message);
      } else {
        // Keep the current media playing. Surface the failure only at the
        // boundary, where retry starts at the next actual recording.
        nextError.current = message;
      }
    } finally {
      if (pending.current?.request === request) {
        pending.current = null;
        setLoading(false);
      }
    }
  }
  function seek(ms: number, ceilingMs?: number) {
    setNotice('');
    const first = activeClipRef.current;
    const prefetched = prefetchedRef.current;
    for (const clip of [first, prefetched]) {
      if (!clip) continue;
      const target = seekInPlaybackClip(clip, ms, ceilingMs);
      if (!target) continue;
      if (clip === first && videoRef.current?.error) continue;
      if (clip !== first) clearTail();
      ended.current = false;
      noNext.current = false;
      nextError.current = '';
      if (clip === first && playerRef.current) {
        playerRef.current.seekTo(target.offset);
        if (intent.current && videoRef.current?.paused && videoRef.current.readyState >= 1) {
          void videoRef.current.play().catch((error: Error) => {
            if (error.name === 'NotAllowedError' && intent.current) blocked();
          });
        }
      } else {
        const positioned = { ...clip, startMs: target.targetMs, initialSeekSec: target.offset };
        setQueueClips(positioned, clip === first ? prefetched : null);
        handlePlayerStatus(intent.current ? 'connecting' : 'idle', intent.current ? '正在定位录像…' : '');
      }
      updateTime(target.targetMs);
      return;
    }
    clearTail();
    videoRef.current?.pause();
    setQueueClips(null, null);
    updateTime(ms);
    if (ctx) {
      setLoading(true);
      handlePlayerStatus('connecting', '正在准备回看…');
      void load(ms, null, ceilingMs);
    }
  }
  function nextIfNeeded(first: NvrPlaybackClip, speed = rate) {
    if (!pending.current && !prefetchedRef.current && !noNext.current && !nextError.current) {
      void load(first.nextMs, first, undefined, speed);
    }
  }
  function setRate(speed: number) {
    setRateState(speed);
    const first = activeClipRef.current;
    const next = prefetchedRef.current;
    const media = videoRef.current;
    if (!first || !media || media.ended) return;
    const remaining = first.entries[first.entries.length - 1].mediaEndSec - media.currentTime;
    const lead = playbackLeadSeconds(speed, first.preparationSeconds);
    if (speed < rate && remaining > 2 * lead && (next || pending.current?.after)) {
      cancelPending();
      if (next) setQueueClips(first, null);
    } else if (intent.current && remaining <= lead) {
      nextIfNeeded(first, speed);
    }
  }
  function progress(clip: NvrPlaybackClip, mediaSeconds: number) {
    if (activeClipRef.current !== clip) return;
    const point = playbackSecondsToWallTime(clip.entries, mediaSeconds);
    if (point) updateTime(point.timeMs);
    const end = clip.entries[clip.entries.length - 1].mediaEndSec;
    if (intent.current && end - mediaSeconds <= playbackLeadSeconds(rate, clip.preparationSeconds)) nextIfNeeded(clip);
  }
  function finished(clip: NvrPlaybackClip) {
    if (activeClipRef.current !== clip) return;
    ended.current = true;
    updateTime(clip.nextMs);
    if (prefetchedRef.current) promote(prefetchedRef.current);
    else if (nextError.current) {
      changeIntent(false);
      handlePlayerStatus('error', nextError.current);
      setNotice(nextError.current);
    } else {
      // A new original can seal between speculative lookup and the actual
      // playback boundary. Check once at the boundary before reporting EOF.
      noNext.current = false;
      setLoading(true);
      handlePlayerStatus('connecting', '正在准备下一段录像…');
      nextIfNeeded(clip);
    }
  }
  function failed(clip: NvrPlaybackClip, message: string) {
    if (activeClipRef.current !== clip) return;
    clearTail();
    setQueueClips(null, null);
    changeIntent(false);
    handlePlayerStatus('error', message);
    setNotice(message);
    setLoading(false);
  }
  function blocked() {
    changeIntent(false);
    handlePlayerStatus('idle');
    setNotice('播放被客户端暂停，请点击画面继续');
  }
  function unexpectedPause() {
    if (!intent.current) return;
    changeIntent(false);
    handlePlayerStatus('idle');
    setNotice('播放已暂停，请点击画面继续');
  }
  function toggle() {
    const next = !intent.current;
    changeIntent(next);
    if (next) setNotice('');
    const video = videoRef.current;
    if (next && video) {
      // Android WebView tracks mediaPlaybackRequiresUserGesture per <video> element;
      // unlock inside the click handler synchronously before async preparation resolves.
      video.muted = mutedRef.current;
      if (activeClipRef.current && video.paused && !video.ended && video.readyState >= 1) {
        void video.play().catch((error: Error) => {
          if (error.name === 'NotAllowedError' && intent.current) blocked();
        });
      } else if (!activeClipRef.current) {
        void video.play().catch(() => {});
      }
    }
    if (next && ended.current) seek(cursor.current);
    else if (next && !activeClipRef.current && !pending.current) seek(cursor.current);
  }
  useEffect(() => () => {
    pending.current?.request.abort();
    if (ctx) {
      for (const clip of [activeClipRef.current, prefetchedRef.current]) {
        if (clip) releasePlaybackClip(ctx, clip.jobId);
      }
    }
    activeClipRef.current = null;
    prefetchedRef.current = null;
  }, [ctx, cameraId]);
  return {
    activeClip, videoRef, playerRef, timeMs, updateTime, playing, rate, setRate, muted, setMuted,
    notice, setNotice, loading, playerStatus, statusDetail, handlePlayerStatus,
    seek, toggle, progress, finished, failed, blocked, unexpectedPause,
  };
}
