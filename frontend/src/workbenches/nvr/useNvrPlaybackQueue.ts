import { useEffect, useRef, useState } from 'react';
import { loadPlaybackClip, playbackLeadSeconds, releasePlaybackClip, seekInPlaybackClip, type NvrPlaybackClip } from '../../lib/nvrContinuousPlayback';
import { playbackSecondsToWallTime } from '../../lib/nvrState';
import type { NvrVideoPlayerHandle } from '../../lib/nvrPlayer';
import type { WorkbenchRuntimeContext } from '../../lib/workbenchClient';

type Pending = { request: AbortController; after: NvrPlaybackClip | null };

/** Only the active clip and one upcoming clip may own subscriptions or a player. */
export function useNvrPlaybackQueue(ctx: WorkbenchRuntimeContext | null, cameraId: string, mediaBase: string | undefined,
  ensureSession: (force?: boolean) => Promise<boolean>, initialMs: number) {
  const [clips, setClips] = useState<NvrPlaybackClip[]>([]);
  const clipsRef = useRef<NvrPlaybackClip[]>([]);
  const players = useRef(new Map<string, { video: HTMLVideoElement; player: NvrVideoPlayerHandle }>());
  const pending = useRef<Pending | null>(null);
  const ended = useRef(false);
  const noNext = useRef(false);
  const nextError = useRef('');
  const [timeMs, setTimeMs] = useState(initialMs);
  const cursor = useRef(initialMs);
  const [playing, setPlaying] = useState(false);
  const intent = useRef(false);
  const [rate, setRateState] = useState(1);
  const [muted, setMuted] = useState(false);
  const [notice, setNotice] = useState('');
  const [loading, setLoading] = useState(false);

  function updateTime(ms: number) {
    cursor.current = ms;
    setTimeMs(ms);
  }
  function changeIntent(next: boolean) {
    intent.current = next;
    setPlaying(next);
  }
  function publish(next: NvrPlaybackClip[]) {
    if (ctx) for (const clip of clipsRef.current) {
      if (!next.some(item => item.jobId === clip.jobId)) releasePlaybackClip(ctx, clip.jobId);
    }
    clipsRef.current = next;
    setClips(next);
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
    publish([next]);
    updateTime(next.startMs);
    setLoading(false);
    setNotice('');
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
          setNotice(ceilingMs !== undefined ? '当天没有可回看的录像' : '已到达最后一段录像');
        }
      } else if (!after || ended.current) {
        promote(clip);
      } else {
        publish([clipsRef.current[0], clip]);
      }
    } catch (err) {
      if (request.signal.aborted) return;
      const message = err instanceof Error ? err.message : '准备回看失败';
      if (!after || ended.current) {
        changeIntent(false);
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
    const first = clipsRef.current[0];
    for (const clip of clipsRef.current) {
      const target = seekInPlaybackClip(clip, ms, ceilingMs);
      const mounted = players.current.get(clip.jobId);
      if (!target || mounted?.video.error) continue;
      if (clip !== first) clearTail();
      ended.current = false;
      noNext.current = false;
      nextError.current = '';
      if (mounted) {
        mounted.player.seekTo(target.offset);
        if (clip !== first) promote(clip);
        else if (intent.current && mounted.video.paused) void mounted.video.play().catch(() => changeIntent(false));
      } else {
        const positioned = { ...clip, startMs: target.targetMs, initialSeekSec: target.offset };
        if (clip !== first) promote(positioned);
        else publish([positioned, ...clipsRef.current.slice(1)]);
      }
      updateTime(target.targetMs);
      return;
    }
    clearTail();
    if (first) players.current.get(first.jobId)?.video.pause();
    publish([]);
    updateTime(ms);
    if (ctx) {
      setLoading(true);
      void load(ms, null, ceilingMs);
    }
  }
  function nextIfNeeded(first: NvrPlaybackClip, speed = rate) {
    if (!pending.current && !clipsRef.current[1] && !noNext.current && !nextError.current) {
      void load(first.nextMs, first, undefined, speed);
    }
  }
  function setRate(speed: number) {
    setRateState(speed);
    const [first, next] = clipsRef.current;
    const media = first && players.current.get(first.jobId)?.video;
    if (!media || media.ended) return;
    const remaining = first.entries[first.entries.length - 1].mediaEndSec - media.currentTime;
    const lead = playbackLeadSeconds(speed, first.preparationSeconds);
    if (speed < rate && remaining > 2 * lead && (next || pending.current?.after)) {
      cancelPending();
      if (next) publish([first]);
    } else if (intent.current && remaining <= lead) {
      nextIfNeeded(first, speed);
    }
  }
  function progress(clip: NvrPlaybackClip, mediaSeconds: number) {
    if (clipsRef.current[0] !== clip) return;
    const point = playbackSecondsToWallTime(clip.entries, mediaSeconds);
    if (point) updateTime(point.timeMs);
    const end = clip.entries[clip.entries.length - 1].mediaEndSec;
    if (intent.current && end - mediaSeconds <= playbackLeadSeconds(rate, clip.preparationSeconds)) nextIfNeeded(clip);
  }
  function finished(clip: NvrPlaybackClip) {
    if (clipsRef.current[0] !== clip) return;
    ended.current = true;
    updateTime(clip.nextMs);
    if (clipsRef.current[1]) promote(clipsRef.current[1]);
    else if (nextError.current) {
      changeIntent(false);
      setNotice(nextError.current);
    } else {
      // A new original can seal between speculative lookup and the actual
      // playback boundary. Check once at the boundary before reporting EOF.
      noNext.current = false;
      setLoading(true);
      nextIfNeeded(clip);
    }
  }
  function failed(clip: NvrPlaybackClip, message: string) {
    if (!clipsRef.current.includes(clip)) return;
    if (clipsRef.current[0] !== clip) {
      nextError.current = message;
      publish([clipsRef.current[0]]);
      return;
    }
    clearTail();
    publish([]);
    changeIntent(false);
    setNotice(message);
    setLoading(false);
  }
  function toggle() {
    const next = !intent.current;
    changeIntent(next);
    if (next && ended.current) seek(cursor.current);
    else if (next && !clipsRef.current.length && !pending.current) seek(cursor.current);
  }
  useEffect(() => () => {
    pending.current?.request.abort();
    if (ctx) for (const clip of clipsRef.current) releasePlaybackClip(ctx, clip.jobId);
    clipsRef.current = [];
  }, [ctx, cameraId]);
  return { clips, players, timeMs, updateTime, playing, rate, setRate, muted, setMuted, notice, setNotice,
    loading, seek, toggle, progress, finished, failed, blocked: () => {
      changeIntent(false);
      setNotice('播放被客户端暂停，请点击画面继续');
    } };
}
