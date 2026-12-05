// Xiaomi NAS Plugin Hub additions to MIoT's resolvePlayerStatus/refreshPlayerStatus.
// The public measurement contains no account or media URL.
const hubStatusContexts = new Map();

function hubReportedSongId(detail) {
  const url = detail.url || detail.stream?.url;
  if (typeof url !== "string" || !url) return 0;
  const path = url.split(/[?#]/, 1)[0];
  const match = /\/api\/v1\/songs\/(\d+)\/play(?:\.[a-z0-9]+)?$/i.exec(path);
  return match ? Number(match[1]) : -1;
}

async function hubReadPlayerStatus(managers, service, account, device, cached, inflight, rawInflight, read, refresh) {
  const manager = await managers.getOrCreate(account, device);
  const key = account + ":" + device;
  const status = manager.getStatus();
  const song = status.current_song;
  let pendingSeek = hubPendingSeek(manager);
  if (pendingSeek) {
    // The MiNA client coalesces in-flight reads and throttles its cache to
    // five seconds. Pending UI updates never wait for a device round-trip.
    void hubObservePausedSeek(manager, pendingSeek).catch(() => {});
    return hubPausedStatus(manager, pendingSeek, cached.get(key)?.volume);
  }
  if (status.state === "idle") {
    hubStatusContexts.delete(key);
    return hubYieldedStatus(manager, cached.get(key)?.volume);
  }
  const started = manager.streamStartedAtMs;
  const previous = hubStatusContexts.get(key);
  if (!previous || previous.started !== started || previous.songId !== song?.id || previous.state !== status.state) {
    hubStatusContexts.set(key, { started, songId: song?.id, state: status.state });
    if (manager.hubStream) manager.hubStream.observation = null;
    const last = cached.get(key);
    if (last) cached.set(key, { ...last, timestamp: 0, observedAt: undefined,
      positionFromDevice: false, playbackRevision: -1 });
    rawInflight.delete(key);
    if (song && started > 0 && (status.state === "playing" || status.state === "paused")) {
      const pending = refresh(manager, service, account, device, true).finally(() => {
        if (inflight.get(key) === pending) inflight.delete(key);
      });
      inflight.set(key, pending);
      // Do not hold the UI open for a slow cloud. Concurrent callers reuse this sample.
      let timer;
      try {
        await Promise.race([pending, new Promise(done => { timer = setTimeout(done, 350); })]);
      } finally {
        if (timer !== undefined) clearTimeout(timer);
      }
    }
  }
  const result = await read(managers, service, account, device);
  const sample = cached.get(key);
  if (manager.state === "idle") {
    hubStatusContexts.delete(key);
    return hubYieldedStatus(manager, sample?.volume);
  }
  pendingSeek = hubPendingSeek(manager);
  if (pendingSeek) return hubPausedStatus(manager, pendingSeek, sample?.volume);
  const active = manager.getCurrentSong();
  result.measurement = null;
  const estimated = manager.getStatus();
  const dispatched = !!active && manager.streamStartedAtMs > 0 &&
    (!manager.hubStream?.native || manager.hubStream.songId === active.id);
  result.positionEstimated = dispatched &&
    (estimated.state === "playing" || estimated.state === "paused") && Number.isFinite(estimated.position);
  result.position = result.positionEstimated ? estimated.position : 0;
  result.seekTransport = manager.hubStream?.native ? "cloud-offset" :
    (manager.getStreamSeekOffsetSec() > 0 ? "cloud-slice" : "cloud");
  if (!dispatched || result.current_song?.id !== active.id) return result;
  if (sample?.positionFromDevice && sample.playbackRevision === manager.getPlaybackRevision() &&
      Number.isFinite(sample.observedAt) && sample.observedAt >= manager.streamStartedAtMs &&
      Date.now() - sample.observedAt <= 10000 && (!sample.hubSongId || sample.hubSongId === active.id) &&
      manager.matchDeviceStream({ status: 1, duration: sample.streamDuration }) === "ours" &&
      (sample.state === "playing" || sample.state === "paused")) {
    const position = sample.position * manager.getPlaybackSpeed() + manager.getStreamSeekOffsetSec();
    const duration = manager.hubStream?.native ? sample.streamDuration : active.duration;
    result.measurement = { songId: active.id, position: Math.min(duration, position),
      duration, sampledAt: sample.observedAt, state: sample.state, source: "mina" };
  }
  const tail = manager.hubStream?.observation;
  if (tail && tail.songId === active.id && estimated.state === "playing" &&
      Date.now() - tail.sampledAt <= 10000 && tail.sampledAt > (result.measurement?.sampledAt || 0)) {
    result.measurement = tail;
  }
  if (result.measurement) {
    result.position = result.measurement.position;
    result.duration = result.measurement.duration;
    result.positionEstimated = false;
  }
  return result;
}
