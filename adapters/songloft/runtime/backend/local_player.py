"""Keep a renderer's current Songloft playlist running after the Hub page closes."""
import mimetypes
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
        self.uri = ""
        self.observed = False
        self.position = 0
        self.since = 0

    def snapshot(self):
        with self.lock:
            song = self.tracks[self.index] if self.tracks else None
            return {"state": self.state, "playlistName": self.playlist, "error": self.error,
                    "song": {k: song[k] for k in ("id", "title", "artist")} if song else None}

    def _start_track(self):
        song = self.tracks[self.index]
        self.uri = self.media_url(self.device, song)
        mime = mimetypes.guess_type(song["file_path"])[0] or "application/octet-stream"
        self.device.set_uri(self.uri, song["title"], mime)
        self.device.play()
        self.state = "playing"
        self.error = ""
        self.observed = False
        self.position = 0
        self.since = time.monotonic()

    def _fail(self, message):
        self.state = "stopped"
        self.error = message

    def play(self, playlist, tracks, index):
        with self.lock:
            self.playlist, self.tracks, self.index = playlist, tracks, index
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
            if self.state == "playing":
                self.device.pause()
                self.position += time.monotonic() - self.since
                self.state = "paused"
            elif self.state == "paused":
                self.device.play()
                self.since = time.monotonic()
                self.state = "playing"
            else:
                raise DlnaError("请先在该音箱上播放一首歌")

    def _advance(self, manual):
        if self.index + 1 == len(self.tracks):
            if manual:
                self.device.stop()
            self.state = "stopped"
            return
        self.index += 1
        try:
            self._start_track()
        except Exception:
            self._fail("音箱未能播放下一首，请检查连接和文件格式")
            raise

    def next(self):
        with self.lock:
            if self.state not in ("playing", "paused"):
                raise DlnaError("请先在该音箱上播放一首歌")
            self._advance(True)

    def _observe(self):
        status = self.device.state()
        reported = status["state"]
        # A different controller took over the renderer. Leave its playback alone.
        current_uri = status.get("uri") or ""
        if current_uri.startswith(("http://", "https://")):
            actual, expected = urlsplit(current_uri), urlsplit(self.uri)
            if (actual.netloc, actual.path) != (expected.netloc, expected.path):
                self.state = "stopped"
                return
        now = time.monotonic()
        if reported in ("PLAYING", "PAUSED_PLAYBACK"):
            self.observed = True
            if status.get("position", 0) > 0:
                self.position = status["position"]
                self.since = now
            elif self.state == "paused" and reported == "PLAYING":
                self.since = now
            elif self.state == "playing" and reported == "PAUSED_PLAYBACK":
                self.position += now - self.since
            self.state = "playing" if reported == "PLAYING" else "paused"
        elif reported in ("NO_MEDIA_PRESENT", "STOPPED"):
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
            self.state = "stopped"
            self.tracks = []
            self.playlist = ""
            self.error = ""
