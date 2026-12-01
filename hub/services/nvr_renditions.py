"""Audio-only FFmpeg conversion on the owner's mounted data pool."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import threading
import time

from ..security import SecurityBoundaryError


FFMPEG = "/usr/bin/ffmpeg"
CACHE_LIMIT = 512 * 1024 * 1024
LIVE_IDLE = 30
_OWNED = re.compile(r"(?:vod|live|work)-[a-z0-9_-]+")


def _open_directory(path):
    """Anchor each component before opening the next on the production NAS."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            if part == "..":
                raise OSError("invalid recording path")
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_regular(path):
    if os.name == "posix":
        parent = _open_directory(path.parent)
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
    else:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("expected a regular media file")
    return os.fdopen(fd, "rb")


def _size(directory):
    total = 0
    for item in directory.iterdir():
        try:
            total += item.stat().st_size
        except FileNotFoundError:
            continue  # FFmpeg rotates live segments and atomically publishes playlists.
    return total


def _stop(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    proc.wait()


def _file_identity(path):
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def _fingerprint(path):
    return hashlib.sha256(f"{path}:{_file_identity(path)}".encode()).hexdigest()


class Renditions:
    def __init__(self, engine, sandbox):
        self.engine = engine
        self.sandbox = sandbox
        self.lock = threading.RLock()
        self.export_lock = threading.Lock()
        self.live_lock = threading.Lock()
        self.live = {}
        self.live_epoch = 0
        self.exports = {}
        self.closed = threading.Event()
        self.reaper = None

    def _cache(self):
        return self.sandbox.ensure_pool_staging_dir("nvr-cache")

    def _reserve(self, root, needed):
        if needed > CACHE_LIMIT:
            raise SecurityBoundaryError("NVR_CACHE_LIMIT", "录像超过单次播放缓存容量", 409)
        with self.live_lock:
            active = {value[1] for value in self.live.values()}
            dirs = [p for p in root.iterdir() if _OWNED.fullmatch(p.name) and not p.is_symlink() and p.is_dir()]
            sizes = {p: _size(p) for p in dirs}
            total = sum(sizes.values())
            for p in sorted(dirs, key=lambda p: p.stat().st_mtime_ns):
                if total + needed <= CACHE_LIMIT:
                    break
                if p not in active:
                    shutil.rmtree(p)
                    total -= sizes[p]
        if total + needed > CACHE_LIMIT:
            raise SecurityBoundaryError("NVR_CACHE_LIMIT", "直播缓存占用空间，暂不能创建回放缓存", 409)
        self.sandbox.assert_pool_space_available(needed)

    def _base(self):
        return [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-n", "-threads", "1"]

    def _hls_args(self, audio, live=False):
        args = ["-map", "0:v:0", "-c:v", "copy"]
        if audio == "aac":
            args += ["-map", "0:a:0?", "-c:a", "aac", "-threads:a", "1", "-b:a", "64k"]
        else:
            args += ["-an"]
        args += ["-f", "hls", "-hls_segment_type", "fmp4", "-hls_time", "4",
                 "-hls_list_size", "5" if live else "0", "-hls_flags",
                 "delete_segments+temp_file" if live else "temp_file",
                 "-hls_segment_filename", "seg%d.m4s", "index.m3u8"]
        return args

    def _run(self, args, dest, limit, timeout, pass_fds=()):
        try:
            proc = subprocess.Popen(args, cwd=dest, stdin=subprocess.DEVNULL, pass_fds=pass_fds,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            raise SecurityBoundaryError("FFMPEG_UNAVAILABLE", "无法启动 FFmpeg", 503) from None
        deadline = time.monotonic() + timeout
        try:
            while proc.poll() is None:
                if self.closed.wait(.25) or time.monotonic() >= deadline:
                    raise SecurityBoundaryError("FFMPEG_TIMEOUT", "音频转换已停止或超时", 503)
                if limit and _size(dest) > limit:
                    raise SecurityBoundaryError("NVR_CACHE_LIMIT", "录像超过播放缓存容量", 409)
            if proc.returncode:
                raise SecurityBoundaryError("FFMPEG_FAILED", "FFmpeg 未能转换这段录像", 422)
        finally:
            _stop(proc)

    def vod(self, source, audio):
        key = _fingerprint(source)
        with self.lock:
            cache = self._cache()
            target = cache / f"vod-{key}-{audio}"
            if target.is_dir() and not target.is_symlink():
                os.utime(target)
                return target
            # Copying video preserves most of the source size. Enforce a hard
            # byte limit on the generated files as well as the pool reserve.
            needed = min(CACHE_LIMIT, source.stat().st_size * 2 + 1024 * 1024)
            self._reserve(cache, needed)
            tmp = Path(tempfile.mkdtemp(prefix="work-", dir=cache))
            try:
                with open_regular(source) as src:
                    use_fd = os.name == "posix"
                    src_name = f"/proc/self/fd/{src.fileno()}" if use_fd else str(source)
                    self._run(self._base() + ["-protocol_whitelist", "file", "-f", "mov", "-i", src_name]
                              + self._hls_args(audio), tmp, needed, 300, (src.fileno(),) if use_fd else ())
                if _size(tmp) > needed or not (tmp / "index.m3u8").is_file():
                    raise SecurityBoundaryError("NVR_CACHE_LIMIT", "转换结果不完整或超出容量", 409)
                tmp.rename(target)
            finally:
                if tmp.exists():
                    shutil.rmtree(tmp)
            return target

    def export(self, source, recording_id, *, create):
        fingerprint = _fingerprint(source)
        root = self.engine.recording_root()
        rel = (root / "NVR-Exports").relative_to(self.sandbox.data_root).as_posix()
        logical = f"{self.sandbox.default_logical_root}/{rel}"
        with self.export_lock:
            existing = self.exports.get(recording_id)
            if existing and existing[0] == fingerprint:
                path = existing[1]
                self.sandbox.normalize_logical_and_host_path(f"{logical}/{path.name}")
                if (path.parent == root / "NVR-Exports" and path.is_file()
                        and _file_identity(path) == existing[2]):
                    return path
            if not create:
                raise SecurityBoundaryError("NVR_EXPORT_MISSING", "请重新准备导出文件", 404)
            _, directory = self.sandbox.ensure_host_dir(logical)
            self.sandbox.assert_pool_space_available(source.stat().st_size * 2)
            # Keep the destination directory and FFmpeg's output descriptor
            # open across conversion. An SMB rename cannot redirect the writer.
            directory_fd = _open_directory(directory) if os.name == "posix" else None
            stem = f"{recording_id}-aac-{secrets.token_hex(12)}"
            partial_name = stem + ".partial"
            dest_fd = None
            created = False
            try:
                dest_fd = os.open(partial_name if directory_fd is not None else directory / partial_name,
                                  os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=directory_fd)
                created = True
                args = self._base()
                args[args.index("-n")] = "-y"
                with open_regular(source) as src:
                    if directory_fd is not None:
                        input_name, output_name = f"/proc/self/fd/{src.fileno()}", f"/proc/self/fd/{dest_fd}"
                        inherited = (src.fileno(), dest_fd)
                    else:
                        input_name, output_name = str(source), str(directory / partial_name)
                        inherited = ()
                    args += ["-protocol_whitelist", "file", "-f", "mov", "-i", input_name, "-map", "0:v:0",
                             "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-threads:a", "1",
                             "-b:a", "64k", "-movflags", "+faststart", "-f", "mp4", output_name]
                    self._run(args, directory, None, 1800, inherited)
                if directory_fd is not None:
                    owner = self.sandbox.data_owner_ids()
                    if os.geteuid() == 0 and owner:
                        os.fchown(dest_fd, *owner)
                    os.fchmod(dest_fd, 0o660)
                    if not os.path.samestat(os.fstat(dest_fd), os.stat(partial_name, dir_fd=directory_fd, follow_symlinks=False)):
                        raise SecurityBoundaryError("NVR_EXPORT_CONFLICT", "导出期间目标发生变化", 409)
                os.close(dest_fd)
                dest_fd = None
                target = directory / f"{recording_id}-aac-{secrets.token_hex(12)}.mp4"
                if directory_fd is not None:
                    os.rename(partial_name, target.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
                else:
                    (directory / partial_name).rename(target)
            finally:
                if dest_fd is not None:
                    os.close(dest_fd)
                try:
                    if created:
                        os.unlink(partial_name if directory_fd is not None else directory / partial_name, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
                finally:
                    if directory_fd is not None:
                        os.close(directory_fd)
            self.exports[recording_id] = (fingerprint, target, _file_identity(target))
            return target

    def live_dir(self, camera_id, quality, *, start):
        key = (camera_id, quality)
        # Existing viewers must not wait behind a long recording export.
        with self.live_lock:
            current = self.live.get(key)
            if current and current[0].poll() is None and (current[1] / "index.m3u8").is_file():
                current[2] = time.monotonic()
                return current[1]
        with self.lock:
            with self.live_lock:
                current = self.live.get(key)
                if current and current[0].poll() is None:
                    current[2] = time.monotonic()
                    return current[1]
                if current:
                    _stop(current[0])
                    shutil.rmtree(current[1], ignore_errors=True)
                    del self.live[key]
                if not start or self.closed.is_set():
                    raise SecurityBoundaryError("NVR_LIVE_UNAVAILABLE", "直播分片已过期", 404)
                if len(self.live) >= 2:
                    raise SecurityBoundaryError("NVR_MEDIA_BUSY", "已有两个带声直播正在转换", 409)
                epoch = self.live_epoch
            # Resolve credentials before allocating a process or temporary files.
            script = self.engine.rtsp_input(camera_id, quality)
            cache = self._cache()
            self._reserve(cache, 32 * 1024 * 1024)
            directory = Path(tempfile.mkdtemp(prefix="live-", dir=cache))
            args = self._base() + ["-protocol_whitelist", "pipe,rtsp,rtp,tcp,udp,tls,crypto",
                                   "-safe", "0", "-f", "concat", "-i", "pipe:0"] + self._hls_args("aac", live=True)
            proc = None
            try:
                proc = subprocess.Popen(args, cwd=directory, stdin=subprocess.PIPE,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                proc.stdin.write(script)
                proc.stdin.close()
            except OSError:
                if proc:
                    _stop(proc)
                shutil.rmtree(directory)
                raise SecurityBoundaryError("FFMPEG_FAILED", "无法启动带声直播", 503) from None
            with self.live_lock:
                if epoch != self.live_epoch or self.closed.is_set():
                    _stop(proc)
                    shutil.rmtree(directory, ignore_errors=True)
                    raise SecurityBoundaryError("STREAM_UNAVAILABLE", "直播设置已变化，请重新播放", 409)
                self.live[key] = [proc, directory, time.monotonic()]
                if self.reaper is None:
                    self.reaper = threading.Thread(target=self._reap, daemon=True)
                    self.reaper.start()
        deadline = time.monotonic() + 12
        while proc.poll() is None and time.monotonic() < deadline:
            if (directory / "index.m3u8").is_file():
                return directory
            self.closed.wait(.1)
        raise SecurityBoundaryError("NVR_LIVE_UNAVAILABLE", "等待带声直播首个分片超时或引擎已退出", 503)

    def _reap(self):
        while not self.closed.wait(1):
            with self.live_lock:
                for key, (proc, directory, last) in list(self.live.items()):
                    if (proc.poll() is not None or time.monotonic() - last > LIVE_IDLE
                            or _size(directory) > 32 * 1024 * 1024):
                        _stop(proc)
                        shutil.rmtree(directory, ignore_errors=True)
                        del self.live[key]

    def stop_live(self, camera_id=None):
        with self.live_lock:
            # A camera change may race between resolving RTSP credentials and
            # publishing a new worker. Prevent that worker from becoming current.
            self.live_epoch += 1
            for key, (proc, directory, _) in list(self.live.items()):
                if camera_id is not None and key[0] != camera_id:
                    continue
                _stop(proc)
                shutil.rmtree(directory, ignore_errors=True)
                del self.live[key]

    def close(self):
        self.closed.set()
        self.stop_live()
        if self.reaper:
            self.reaper.join()
        # In-flight conversions observe closed, terminate and reap FFmpeg
        # before the service's daemon request threads are allowed to exit.
        with self.lock, self.export_lock:
            pass
