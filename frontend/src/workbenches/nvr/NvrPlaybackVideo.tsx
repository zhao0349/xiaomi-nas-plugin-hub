import React, { useEffect, useRef } from 'react';
import { attachNvrVideoPlayer, type NvrVideoPlayerHandle, type NvrVideoPlayerStatus } from '../../lib/nvrPlayer';
import type { NvrPlaybackClip } from '../../lib/nvrContinuousPlayback';

interface Props {
  clip: NvrPlaybackClip | null;
  cameraName?: string;
  playing: boolean;
  rate: number;
  muted: boolean;
  videoRef: React.RefObject<HTMLVideoElement | null>;
  playerRef: React.RefObject<NvrVideoPlayerHandle | null>;
  ensureSession: (force?: boolean) => Promise<boolean>;
  onStatusChange: (status: NvrVideoPlayerStatus, detail?: string) => void;
  onProgress: (clip: NvrPlaybackClip, seconds: number) => void;
  onEnded: (clip: NvrPlaybackClip) => void;
  onError: (clip: NvrPlaybackClip, reason: string) => void;
  onBlocked: () => void;
  onUnexpectedPause: () => void;
}

export function NvrPlaybackVideo(props: Props) {
  const { clip, cameraName, playing, muted, rate, videoRef, playerRef } = props;
  const trimmedCameraName = cameraName?.trim();
  const latest = useRef(props);
  latest.current = props;

  function syncPlayState() {
    const video = videoRef.current;
    const current = latest.current;
    if (!video || !current.clip) return;
    if (!current.playing) {
      video.pause();
    } else if (video.paused && !video.ended && video.readyState >= 1) {
      void video.play().catch((error: Error) => {
        if (error.name === 'NotAllowedError' && latest.current.playing) {
          latest.current.onBlocked();
        }
      });
    }
  }

  useEffect(() => {
    const video = videoRef.current;
    if (!video || !clip) {
      playerRef.current = null;
      return;
    }
    video.muted = latest.current.muted;
    const handle = attachNvrVideoPlayer({
      video,
      kind: 'hls',
      sourceUrl: clip.url,
      isLive: false,
      autoPlay: latest.current.playing,
      shouldResume: () => latest.current.playing,
      playbackRate: latest.current.rate,
      initialSeekSec: clip.initialSeekSec,
      muted: latest.current.muted,
      ensureSession: latest.current.ensureSession,
      onStatusChange: (status, detail) => latest.current.onStatusChange(status, detail),
      onPlayBlocked: () => latest.current.onBlocked(),
      onUnexpectedPause: () => latest.current.onUnexpectedPause(),
      onEnded: () => latest.current.onEnded(clip),
      onMediaError: (reason) => latest.current.onError(clip, reason),
    });
    playerRef.current = handle;
    return () => {
      if (playerRef.current === handle) playerRef.current = null;
      handle.destroy();
    };
  }, [clip, videoRef, playerRef]);

  useEffect(() => {
    syncPlayState();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- syncPlayState reads latest.current and videoRef; effect is intentionally keyed on playing.
  }, [playing]);

  useEffect(() => {
    const video = videoRef.current;
    if (video) video.muted = muted;
    playerRef.current?.setMuted(muted);
  }, [muted, videoRef, playerRef]);

  useEffect(() => {
    playerRef.current?.setPlaybackRate(rate);
  }, [rate, playerRef]);

  return (
    <video
      ref={videoRef}
      className="hg-nvr-video"
      data-testid="nvr-playback-video"
      aria-label={trimmedCameraName ? `${trimmedCameraName} 历史回放视频` : '历史回放视频'}
      playsInline
      controls={false}
      preload="auto"
      disablePictureInPicture
      onLoadedData={syncPlayState}
      onTimeUpdate={(event) => {
        const active = latest.current.clip;
        if (active) latest.current.onProgress(active, event.currentTarget.currentTime);
      }}
    />
  );
}
