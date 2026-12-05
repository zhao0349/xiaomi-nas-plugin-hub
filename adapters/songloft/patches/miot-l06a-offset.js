// Xiaomi NAS Plugin Hub. L06A accepts a complete local stream plus offsets in
// milliseconds through player_play_music and reports its song position in milliseconds.
let hubStreamSequence = 0;

function hubStreamRequest(song, speed, offset, targets) {
  if (song.type !== "local" || speed !== 1 || targets.length !== 1 || !(song.duration > 0)) return null;
  // Keep this string out of JS number arithmetic. Even adjacent streams dispatched
  // at the same instant remain distinguishable if firmware serializes IDs as numbers.
  const suffix = ((++hubStreamSequence % 1024) * 512).toString().padStart(6, "0");
  return { audioId: Date.now().toString() + suffix, offset: Math.floor(offset * 1000),
    duration: Math.round(song.duration * 1000), native: false };
}

function hubAudioIdMatches(observed, expected) {
  return typeof observed === "number" ? observed === Number(expected) : observed === expected;
}

function hubNativeTailState(manager, sample) {
  const stream = manager.hubStream;
  if (!stream?.native || !sample.hasPosition || sample.status !== 1) return sample;
  if (!hubAudioIdMatches(sample.hubAudioId, stream.audioId) || sample.sampledAt < manager.streamStartedAtMs) {
    return { status: -1, position: 0, duration: 0, hasPosition: false };
  }
  if (sample.duration > 0 && sample.sampledAt > (stream.observation?.sampledAt || 0)) {
    stream.observation = { songId: manager.getCurrentSong()?.id, position: sample.position,
      duration: sample.duration, sampledAt: sample.sampledAt, state: "playing", source: "mina" };
  }
  return sample;
}

// On this firmware a native seek replays the interval [requested offset, end].
// Compare two actual positions from the same marked stream. An ordinary
// forward-moving long song or a fixed position during buffering is not a wrap.
function hubNativeTailWrapped(stream, previous, current, elapsed) {
  if (!stream?.native || !(stream.offset > 0) || !hubAudioIdMatches(current.hubAudioId, stream.audioId) ||
      !(elapsed > 0 && elapsed <= 10)) return false;
  const start = stream.offset / 1000;
  const end = current.duration;
  const span = end - start;
  if (!(span > 0) || previous.position < start || current.position < start ||
      previous.position > end + 0.05 || current.position > end + 0.05) return false;
  const advance = current.position - previous.position;
  if (current.position >= end && advance > 0) return true;
  if (advance < -0.04 && end - previous.position <= elapsed + 0.8 &&
      current.position - start <= elapsed + 0.8) return true;
  // One last second can loop entirely between probes, leaving even the next
  // reported position slightly ahead. Match complete periods in the measured
  // phase change only for these short tails, and require actual movement.
  if (span > 2 || Math.abs(advance) < 0.04) return false;
  const missing = elapsed - advance;
  const loops = Math.round(missing / span);
  return loops >= 1 && Math.abs(missing - loops * span) <= Math.min(0.2, span / 4);
}

function hubL06APlayback(client, device, url, hardware, config, request, isCurrent, encode, fallback) {
  if (!request || hardware !== "L06A" || !config.indicator_light_enabled || config.touchscreen_lyrics_enabled ||
      config.force_mp3 || config.volume_normalize ||
      (config.default_cover_id && config.default_cover_id !== "1732418460076477549") ||
      (config.music_api_model_disabled || []).includes(hardware)) return fallback;
  const complete = encode(url.replace(/&seek=\d+(?=&|$)/, ""), config.server_host);
  return async () => {
    if (!isCurrent()) return false;
    const stream = { url: complete, offset_in_ms: request.offset, duration_in_ms: request.duration };
    const ok = await client.playByMusicURL(device, complete, true, request.audioId, "play-music:hub", isCurrent, stream);
    if (!isCurrent()) return false;
    if (!ok) return fallback();
    request.native = true;
    return true;
  };
}
