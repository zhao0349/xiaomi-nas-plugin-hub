"""Keep a renderer's current Songloft playlist running after the Hub page closes."""
import mimetypes
import random
import threading
import time
from urllib.parse import urlsplit

from xmhub_songloft.dlna import DlnaError


class LocalPlayer:
    def __init__(self, device, media_url):
        self.device = device
        self.media_url = media_url
        self.lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._generation = 0
        self._close_gen = 0
        self._in_flight = 0
        self.thread = None
        self.state = "stopped"
        self.error = ""
        self.tracks = []
        self.index = 0
        self.playlist = ""
        self.playlist_id = None
        self.mode = "order"
        self.random_played = set()
        self.uri = ""
        self.observed = False
        self.pause_requested = False
        self.resume_position = None
        self.position = 0
        self.sampled_at_ms = None
        self.duration = 0
        self.since = 0

    def snapshot(self):
        with self._state_lock:
            song = self.tracks[self.index] if self.tracks else None
            active = song is not None and self.state in ("playing", "paused") and self.resume_position is None
            sampled = self.sampled_at_ms if active else None
            return {"state": self.state, "playlistName": self.playlist, "playlistId": self.playlist_id,
                    "mode": self.mode, "position": self.resume_position if self.resume_position is not None else int(self.position),
                    "seekPending": self.resume_position is not None, "duration": self.duration, "error": self.error,
                    "positionConfirmed": sampled is not None, "positionEstimated": active and sampled is None,
                    "positionSampledAtMs": sampled,
                    "positionSampleAgeMs": max(0, time.time_ns() // 1000000 - sampled) if sampled is not None else None,
                    "song": {k: song[k] for k in ("id", "title", "artist")} if song else None}

    def _start_device(self, device, song):
        uri = self.media_url(device, song)
        mime = song.get("media_mime") or mimetypes.guess_type(song["file_path"])[0] or "application/octet-stream"
        device.set_uri(uri, song["title"], mime)
        device.play()
        return uri

    def _commit_started(self, song, uri):
        self.uri = uri
        self.state = "playing"
        self.error = ""
        self.observed = False
        self.pause_requested = False
        self.resume_position = None
        self.sampled_at_ms = None
        self.position = 0
        self.duration = song["duration"]
        self.since = time.monotonic()

    def _fail(self, message):
        self.resume_position = None
        self.state = "stopped"
        self.error = message

    def _another_stream(self, status, expected_uri=None):
        uri = status.get("uri") or ""
        if not uri.startswith(("http://", "https://")):
            return False
        actual, expected = urlsplit(uri), urlsplit(self.uri if expected_uri is None else expected_uri)
        return ((actual.netloc, actual.path) != (expected.netloc, expected.path)
                or bool(actual.query and actual.query != expected.query))

    def play(self, playlist, tracks, index, *, playlist_id=None, mode=None):
        with self.lock:
            song = tracks[index]
            with self._state_lock:
                self._in_flight += 1
                self._generation += 1
                close_gen = self._close_gen
                device = self.device
            try:
                uri = self._start_device(device, song)
            except Exception:
                with self._state_lock:
                    if self._close_gen == close_gen:
                        self.playlist, self.tracks, self.index = playlist, tracks, index
                        self.playlist_id = playlist_id
                        if mode:
                            self.mode = mode
                        self.random_played.clear()
                        self.sampled_at_ms = None
                        self.position = 0
                        self.duration = song["duration"]
                        self._fail("音箱未能开始播放，请检查音箱状态和文件格式")
                raise
            else:
                with self._state_lock:
                    if self._close_gen == close_gen:
                        self.playlist, self.tracks, self.index = playlist, tracks, index
                        self.playlist_id = playlist_id
                        if mode:
                            self.mode = mode
                        self.random_played.clear()
                        self._commit_started(song, uri)
                        if self.thread is None:
                            self.thread = threading.Thread(target=self._monitor, name="songloft-dlna-queue", daemon=True)
                            self.thread.start()
            finally:
                with self._state_lock:
                    self._in_flight -= 1
                    self._generation += 1

    def toggle(self):
        with self.lock:
            with self._state_lock:
                state = self.state
                if state not in ("playing", "paused"):
                    raise DlnaError("请先在该音箱上播放一首歌")
                self._in_flight += 1
                self._generation += 1
                close_gen = self._close_gen
                device = self.device
                expected_uri = self.uri
                resume_position = self.resume_position
                pause_requested = self.pause_requested
            try:
                if state == "playing":
                    device.pause()
                    with self._state_lock:
                        if self._close_gen != close_gen:
                            return
                        self.sampled_at_ms = None
                        self.state = "paused"
                        self.pause_requested = True
                        self.since = time.monotonic()
                else:
                    status = device.state()
                    with self._state_lock:
                        if self._close_gen != close_gen:
                            return
                    if self._another_stream(status, expected_uri):
                        err = "音箱正在播放其他内容，请重新点歌"
                        with self._state_lock:
                            if self._close_gen == close_gen:
                                self.sampled_at_ms = None
                                self._fail(err)
                        raise DlnaError(err)
                    new_position = None
                    clear_resume = False
                    if resume_position is not None:
                        # Seek can start a paused L06A. Issue it only on explicit resume.
                        target = resume_position
                        device.seek(target)
                        device.play()
                        new_position = target
                        clear_resume = True
                    elif pause_requested and status["state"] == "STOPPED" and (status["position"] or 0) > 0:
                        # L06A reports PLAYING after Play, but the stream remains at
                        # the paused offset until an explicit REL_TIME seek resumes it.
                        try:
                            device.play()
                            device.seek(status["position"])
                        except DlnaError:
                            device.pause()
                            raise
                        new_position = status["position"]
                    else:
                        device.play()
                    with self._state_lock:
                        if self._close_gen != close_gen:
                            return
                        self.sampled_at_ms = None
                        if new_position is not None:
                            self.position = new_position
                        if clear_resume:
                            self.resume_position = None
                        self.since = time.monotonic()
                        self.observed = False
                        self.state = "playing"
                        self.pause_requested = False
            finally:
                with self._state_lock:
                    self._in_flight -= 1
                    self._generation += 1

    def set_mode(self, mode):
        with self.lock:
            with self._state_lock:
                self.mode = mode
                self.random_played.clear()

    def seek(self, position):
        with self.lock:
            with self._state_lock:
                if self.state not in ("playing", "paused") or not self.duration:
                    raise DlnaError("当前歌曲无法调整进度")
                position = min(position, max(0, int(self.duration) - 3))
                if self.state == "paused":
                    self.sampled_at_ms = None
                    self._generation += 1
                    self.resume_position = position
                    return position
                self._in_flight += 1
                self._generation += 1
                close_gen = self._close_gen
                device = self.device
            try:
                device.seek(position)
                with self._state_lock:
                    if self._close_gen != close_gen:
                        return
                    self.sampled_at_ms = None
                    self.position = position
                    self.since = time.monotonic()
                    self.observed = False
            finally:
                with self._state_lock:
                    self._in_flight -= 1
                    self._generation += 1

    def _advance(self, stop_if_last, direction=1, manual=False, expected_gen=None, settled_gen=None):
        with self.lock:
            with self._state_lock:
                if expected_gen is not None and self._generation != expected_gen:
                    return
                count = len(self.tracks)
                next_random_played = set(self.random_played)
                if self.mode == "random" and direction > 0:
                    next_random_played.add(self.index)
                    remaining = [i for i in range(count) if i not in next_random_played]
                    if not remaining:
                        next_random_played = {self.index} if count > 1 else set()
                        remaining = [i for i in range(count) if i not in next_random_played]
                    index = random.choice(remaining)
                elif self.mode == "single" and not manual:
                    index = self.index
                elif self.mode in ("single", "loop", "random"):
                    index = (self.index + direction) % count
                else:
                    index = self.index + direction
                if index < 0:
                    raise DlnaError("已经是歌单的第一首")
                self._in_flight += 1
                self._generation += 1
                close_gen = self._close_gen
                device = self.device
                song = self.tracks[index] if index != count else None
            try:
                if index == count:
                    if stop_if_last:
                        device.stop()
                    with self._state_lock:
                        if self._close_gen == close_gen:
                            self.state = "stopped"
                            self.resume_position = None
                            self.sampled_at_ms = None
                    return
                try:
                    uri = self._start_device(device, song)
                except Exception:
                    with self._state_lock:
                        if self._close_gen == close_gen:
                            self.index = index
                            self.random_played = next_random_played
                            self.sampled_at_ms = None
                            self.position = 0
                            self.duration = song["duration"]
                            self._fail("音箱未能播放下一首，请检查连接和文件格式")
                    raise
                with self._state_lock:
                    if self._close_gen == close_gen:
                        self.index = index
                        self.random_played = next_random_played
                        self._commit_started(song, uri)
            finally:
                with self._state_lock:
                    self._in_flight -= 1
                    self._generation += 1
                    if settled_gen is not None and self._close_gen == close_gen:
                        settled_gen[0] = self._generation

    def step(self, direction):
        with self.lock:
            with self._state_lock:
                if self.state not in ("playing", "paused"):
                    raise DlnaError("请先在该音箱上播放一首歌")
            self._advance(True, direction, manual=True)

    def _observe(self, settled_gen=None):
        with self._state_lock:
            if self._in_flight or self.state not in ("playing", "paused") or not self.tracks:
                return
            gen = self._generation
            device = self.device
        status = device.state()
        advance_stop_if_last = None
        with self._state_lock:
            if self._in_flight or self._generation != gen or self.state not in ("playing", "paused") or not self.tracks:
                return
            reported = status["state"]
            # A different controller took over the renderer. Leave its playback alone.
            if self._another_stream(status):
                self.state = "stopped"
                self.resume_position = None
                return
            now = time.monotonic()
            if reported in ("PLAYING", "PAUSED_PLAYBACK"):
                if self.pause_requested and reported == "PLAYING" and now - self.since < 2:
                    return
                if reported == "PLAYING":
                    self.resume_position = None
                position = status.get("position")
                duration = status.get("duration") or self.tracks[self.index]["duration"]
                self.duration = duration
                # L06A fetches the same URI again at EOF without reporting STOPPED.
                # Require an observed end, elapsed playback time and a return to the
                # opening seconds. An ordinary backward seek must stay on this song.
                if (reported == "PLAYING" and self.state == "playing" and self.observed
                        and duration and self.position >= max(duration - 3, duration * 0.7)
                        and self.position + now - self.since >= duration - 1
                        and position is not None and position <= min(3, duration * 0.25) and position < self.position):
                    advance_stop_if_last = True
                else:
                    self.observed = True
                    if position is not None:
                        self.sampled_at_ms = time.time_ns() // 1000000
                        if position > 0 or self.position > 0 or self.state == "paused" and reported == "PLAYING":
                            self.since = now
                        self.position = position
                    else:
                        self.sampled_at_ms = None
                        if self.state == "playing" and reported == "PAUSED_PLAYBACK":
                            self.position += now - self.since
                        elif self.state == "paused" and reported == "PLAYING":
                            self.since = now
                    self.state = "playing" if reported == "PLAYING" else "paused"
            elif reported in ("NO_MEDIA_PRESENT", "STOPPED"):
                if self.pause_requested and reported == "STOPPED":
                    # L06A acknowledges Pause but reports STOPPED at the retained
                    # playback position. Keep the queue available for Play/resume.
                    self.state = "paused"
                    self.sampled_at_ms = None
                    if status.get("position") is not None:
                        self.position = status["position"]
                        self.sampled_at_ms = time.time_ns() // 1000000
                    return
                if not self.observed and now - self.since < 10:
                    return  # Some renderers briefly report STOPPED during buffering.
                duration = status.get("duration") or self.tracks[self.index]["duration"]
                elapsed = self.position + (now - self.since if self.state == "playing" else 0)
                if self.observed and self.state == "playing" and (not duration or elapsed >= duration - 2.5):
                    advance_stop_if_last = False
                elif not self.observed:
                    self._fail("音箱未报告播放成功，请检查它是否支持该音频格式")
                else:
                    self.state = "stopped"
                    self.resume_position = None
        if advance_stop_if_last is not None:
            self._advance(advance_stop_if_last, expected_gen=gen, settled_gen=settled_gen)

    def _monitor(self):
        failures = 0
        while True:
            time.sleep(1)
            with self._state_lock:
                if self.state not in ("playing", "paused"):
                    self.thread = None
                    return
                if self._in_flight:
                    continue
                gen = self._generation
            settled_gen = [gen]
            try:
                self._observe(settled_gen)
                failures = 0
            except (OSError, DlnaError) as exc:
                with self._state_lock:
                    if self._in_flight or self._generation != settled_gen[0]:
                        failures = 0
                        continue
                    failures += 1
                    if failures >= 3:
                        self._fail(str(exc))
            except Exception:
                with self._state_lock:
                    if self._in_flight or self._generation != settled_gen[0]:
                        failures = 0
                        continue
                    self._fail("读取本地队列或生成下一首的播放地址失败，请重新播放")

    def close(self):
        with self._state_lock:
            self._close_gen += 1
            self._generation += 1
            self.resume_position = None
            self.state = "stopped"
            self.tracks = []
            self.index = 0
            self.playlist = ""
            self.playlist_id = None
            self.position = 0
            self.duration = 0
            self.sampled_at_ms = None
            self.uri = ""
            self.observed = False
            self.pause_requested = False
            self.error = ""
