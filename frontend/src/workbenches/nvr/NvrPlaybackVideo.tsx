import React, { useEffect, useRef } from 'react';
import { attachNvrVideoPlayer, type NvrVideoPlayerHandle } from '../../lib/nvrPlayer';
import type { NvrPlaybackClip } from '../../lib/nvrContinuousPlayback';

interface Props {
  clip: NvrPlaybackClip;
  active: boolean;
  playing: boolean;
  rate: number;
  muted: boolean;
  players: React.MutableRefObject<Map<string, { video: HTMLVideoElement; player: NvrVideoPlayerHandle }>>;
  ensureSession: (force?: boolean) => Promise<boolean>;
  onProgress: (clip: NvrPlaybackClip, seconds: number) => void;
  onEnded: (clip: NvrPlaybackClip) => void;
  onError: (clip: NvrPlaybackClip, reason: string) => void;
  onBlocked: () => void;
}

export function NvrPlaybackVideo(props: Props) {
  const { clip, active, playing, muted, rate, players } = props;
  const ref = useRef<HTMLVideoElement>(null);
  const player = useRef<NvrVideoPlayerHandle | null>(null);
  const latest = useRef(props);
  latest.current = props;

  function applyIntent() {
    const video = ref.current;
    const current = latest.current;
    if (!video) return;
    if (!current.active || !current.playing) {
      video.pause();
    } else if (video.paused && !video.ended && video.readyState >= 2) {
      void video.play().catch((error: Error) => {
        if (error.name === 'NotAllowedError' && latest.current.active && latest.current.playing) {
          latest.current.onBlocked();
        }
      });
    }
  }
  useEffect(() => {
    const video = ref.current!;
    const handle = attachNvrVideoPlayer({
      video, kind: 'hls', sourceUrl: clip.url, isLive: false, autoPlay: false, muted: latest.current.muted,
      shouldResume: () => latest.current.active && latest.current.playing,
      playbackRate: latest.current.rate, initialSeekSec: clip.initialSeekSec, ensureSession: latest.current.ensureSession,
      onEnded: () => latest.current.onEnded(clip),
      onMediaError: (reason) => latest.current.onError(clip, reason),
    });
    player.current = handle;
    players.current.set(clip.jobId, { video, player: handle });
    return () => { players.current.delete(clip.jobId); player.current = null; handle.destroy(); };
  }, [clip, players]);
  useEffect(() => {
    applyIntent();
  }, [active, playing]);
  useEffect(() => { player.current?.setMuted(!active || muted); }, [active, muted]);
  useEffect(() => { player.current?.setPlaybackRate(rate); }, [rate]);
  return <video ref={ref} className="hg-nvr-video" style={active ? undefined : { display: 'none' }}
    aria-hidden={!active} data-testid={active ? 'nvr-playback-video' : 'nvr-upcoming-video'}
    playsInline controls={false} preload="auto" disablePictureInPicture
    onLoadedData={applyIntent} onCanPlay={applyIntent}
    onTimeUpdate={event => { if (active) props.onProgress(clip, event.currentTarget.currentTime); }} />;
}
