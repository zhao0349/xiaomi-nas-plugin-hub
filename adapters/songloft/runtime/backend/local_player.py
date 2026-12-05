"""Keep a renderer's current Songloft playlist running after the Hub page closes."""
import mimetypes
import random
import threading
import time
from urllib.parse import urlsplit

from dlna import DlnaError


class LocalPlayer:
    def __init__(self, device, media_url):
        self.device = device
        self.media_url = media_url
        self.lock = threading.RLock()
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
        with self.lock:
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

    def _start_track(self):
        self.resume_position = None
        self.sampled_at_ms = None
        song = self.tracks[self.index]
        self.uri = self.media_url(self.device, song)
        mime = song.get("media_mime") or mimetypes.guess_type(song["file_path"])[0] or "application/octet-stream"
        self.device.set_uri(self.uri, song["title"], mime)
        self.device.play()
        self.state = "playing"
        self.error = ""
        self.observed = False
        self.pause_requested = False
        self.position = 0
        self.duration = song["duration"]
        self.since = time.monotonic()

    def _fail(self, message):
        self.resume_position = None
        self.state = "stopped"
        self.error = message

    def _another_stream(self, status):
        uri = status.get("uri") or ""
        if not uri.startswith(("http://", "https://")):
            return False
        actual, expected = urlsplit(uri), urlsplit(self.uri)
        return ((actual.netloc, actual.path) != (expected.netloc, expected.path)
                or bool(actual.query and actual.query != expected.query))

    def play(self, playlist, tracks, index, *, playlist_id=None, mode=None):
        with self.lock:
            self.playlist, self.tracks, self.index = playlist, tracks, index
            self.playlist_id = playlist_id
            if mode:
                self.mode = mode
            self.random_played.clear()
            try:
                self._start_track()
            except Exception:
                self._fail("音箱未能开始播放，请检查音箱状态和文件格式")
                raise
            if self.thread is None:
                self.thread = threading.Thread(target=self._monitor, name="songloft-dlna-queue", daemon=True)
                self.thread.start()

    def toggle(self):
        with self.lock:
            self.sampled_at_ms = None
            if self.state == "playing":
                self.device.pause()
                self.state = "paused"
                self.pause_requested = True
                self.since = time.monotonic()
            elif self.state == "paused":
                status = self.device.state()
                if self._another_stream(status):
                    self._fail("音箱正在播放其他内容，请重新点歌")
                    raise DlnaError(self.error)
                if self.resume_position is not None:
                    # Seek can start a paused L06A. Issue it only on explicit resume.
                    target = self.resume_position
                    self.device.seek(target)
                    self.device.play()
                    self.position = target
                    self.resume_position = None
                elif self.pause_requested and status["state"] == "STOPPED" and (status["position"] or 0) > 0:
                    # L06A reports PLAYING after Play, but the stream remains at
                    # the paused offset until an explicit REL_TIME seek resumes it.
                    try:
                        self.device.play()
                        self.device.seek(status["position"])
                    except DlnaError:
                        self.device.pause()
                        raise
                    self.position = status["position"]
                else:
                    self.device.play()
                self.since = time.monotonic()
                self.observed = False
                self.state = "playing"
                self.pause_requested = False
            else:
                raise DlnaError("请先在该音箱上播放一首歌")

    def set_mode(self, mode):
        with self.lock:
            self.mode = mode
            self.random_played.clear()

    def seek(self, position):
        with self.lock:
            if self.state not in ("playing", "paused") or not self.duration:
                raise DlnaError("当前歌曲无法调整进度")
            position = min(position, max(0, int(self.duration) - 3))
            self.sampled_at_ms = None
            if self.state == "paused":
                self.resume_position = position
                return position
            self.device.seek(position)
            self.position = position
            self.since = time.monotonic()
            self.observed = False

    def _advance(self, stop_if_last, direction=1, manual=False):
        count = len(self.tracks)
        if self.mode == "random" and direction > 0:
            self.random_played.add(self.index)
            remaining = [i for i in range(count) if i not in self.random_played]
            if not remaining:
                self.random_played = {self.index} if count > 1 else set()
                remaining = [i for i in range(count) if i not in self.random_played]
            index = random.choice(remaining)
        elif self.mode == "single" and not manual:
            index = self.index
        elif self.mode in ("single", "loop", "random"):
            index = (self.index + direction) % count
        else:
            index = self.index + direction
        if index < 0:
            raise DlnaError("已经是歌单的第一首")
        if index == count:
            if stop_if_last:
                self.device.stop()
            self.state = "stopped"
            self.resume_position = None
            return
        self.index = index
        try:
            self._start_track()
        except Exception:
            self._fail("音箱未能播放下一首，请检查连接和文件格式")
            raise

    def step(self, direction):
        with self.lock:
            if self.state not in ("playing", "paused"):
                raise DlnaError("请先在该音箱上播放一首歌")
            self._advance(True, direction, manual=True)

    def _observe(self):
        status = self.device.state()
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
                self._advance(True)
                return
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
                self._advance(False)
            elif not self.observed:
                self._fail("音箱未报告播放成功，请检查它是否支持该音频格式")
            else:
                self.state = "stopped"
                self.resume_position = None

    def _monitor(self):
        failures = 0
        while True:
            time.sleep(1)
            with self.lock:
                if self.state not in ("playing", "paused"):
                    self.thread = None
                    return
                try:
                    self._observe()
                    failures = 0
                except (OSError, DlnaError) as exc:
                    failures += 1
                    if failures >= 3:
                        self._fail(str(exc))
                except Exception:
                    self._fail("读取本地队列或生成下一首的播放地址失败，请重新播放")

    def close(self):
        with self.lock:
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
