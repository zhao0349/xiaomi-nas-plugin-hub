// A paused speaker has not moved. Keep its planned resume position separate
// from measured device progress until the owner actually requests playback.
function hubPendingSeek(manager) {
  const pending = manager.hubPausedSeek;
  return pending && manager.state === "paused" && !manager.externalPlayback &&
    manager.playbackEpoch === pending.epoch && manager.getPlaybackRevision() === pending.generation &&
    manager.playlistId === pending.playlistId && manager.getCurrentSong()?.id === pending.songId ? pending : null;
}

function hubRememberPausedSeek(manager, position, previous) {
  const song = manager.getCurrentSong();
  manager.pausedPositionSec = position;
  manager.hubPausedSeek = { position, songId: song.id, playlistId: manager.playlistId,
    epoch: manager.playbackEpoch, generation: manager.getPlaybackRevision(),
    since: previous?.since ?? Date.now(), sample: previous?.sample };
}

function hubPausedStatus(manager, pending, volume) {
  return { ...manager.getStatus(), position: pending.position, seekPending: true, measurement: null,
    positionEstimated: false, seekTransport: manager.hubStream?.native ? "cloud-offset" : "cloud",
    volume: volume ?? -1 };
}

async function hubObservePausedSeek(manager, pending, verify = false) {
  if (pending.dispatching || hubPendingSeek(manager) !== pending) return;
  const sample = await manager.minaService.getPlayState(manager.accountId, manager.deviceId, { verify });
  if (pending.dispatching || hubPendingSeek(manager) !== pending || !(sample.sampledAt > pending.since) ||
      !(sample.sampledAt > (pending.sample?.sampledAt || 0)) || sample.status < 0) return;
  const previous = pending.sample;
  pending.sample = sample;
  // A delayed PLAYING report from just before pause may still reach MiNA.
  if (sample.status !== 1 || sample.sampledAt < pending.since + 1000) return;
  const native = manager.hubStream?.native;
  const marked = native && sample.hubAudioId !== undefined && sample.hubAudioId !== null && sample.hubAudioId !== "";
  const ours = marked ? hubAudioIdMatches(sample.hubAudioId, manager.hubStream.audioId) :
    manager.matchDeviceStream(sample) === "ours";
  const confirmedForeign = marked && !ours;
  const wasPaused = previous && (previous.status === 0 || previous.status === 2);
  const moving = previous?.status === 1 && sample.sampledAt - previous.sampledAt >= 400 &&
    (sample.hasPosition && previous.hasPosition ? sample.position > previous.position + 0.1 :
      sample.sampledAt - previous.sampledAt >= 4000);
  if (!confirmedForeign && !wasPaused && !moving) return;
  manager.hubPausedSeek = null;
  if (ours && sample.hasPosition) {
    const absolute = sample.position * manager.getPlaybackSpeed() + manager.getStreamSeekOffsetSec();
    manager.state = "playing";
    manager.hardStopped = false;
    manager.resetAutoNextTimer(absolute, true);
  } else {
    // Another controller owns the speaker. Release the old queue locally.
    manager.prepareForNewPlayback();
    manager.streamStartedAtMs = 0;
    manager.hubSeekYielded = true;
  }
  await manager.persistState();
}

function hubResumePausedSeek(manager, pending, options) {
  if (pending.resume) return pending.resume;
  pending.resume = (async () => {
    if (Date.now() >= pending.since + 1000) {
      await hubObservePausedSeek(manager, pending);
      if (hubPendingSeek(manager) === pending && pending.sample?.status === 1) {
        // No page need be open to notice a physical resume. Confirm motion
        // only when the first read actually conflicts with the paused queue.
        await new Promise(done => setTimeout(done, 500));
        await hubObservePausedSeek(manager, pending, true);
      }
    }
    if (hubPendingSeek(manager) !== pending) return manager.state === "playing" && !manager.hubSeekYielded;
    const song = manager.getCurrentSong();
    const fallback = Math.min(pending.position, Math.max(0, Math.ceil(song.duration - 3) - 1));
    pending.dispatching = true;
    try {
      return await manager.playCurrent({ seekSeconds: fallback, hubRequestedSeek: pending.position,
        hubResumePending: pending, skipAnnouncement: true, isCurrent: options?.isCurrent });
    } finally {
      pending.dispatching = false;
    }
  })()
    .finally(() => { pending.resume = null; });
  return pending.resume;
}
