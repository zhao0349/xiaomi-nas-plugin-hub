"""Bounded, shared preparation of static history ranges and explicit exports.

Browsing never enters this module. A single worker prepares only requested
media; each caller owns a subscription so cancelling a seek cannot cancel a
second viewer of the same range.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import timedelta
import ctypes
import errno
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time

from shared.plugin_runtime.security import SecurityBoundaryError
from .nvr_media_process import limited_command
from .nvr_mp4 import inspect_mp4, media_identity
from .nvr_renditions import MOV_INPUT_OPTIONS, VOD_LIMIT, _open_directory, open_regular

try:
    from shared.plugin_runtime import log_utils as _log_utils
except ImportError:  # pragma: no cover - isolated tests without hub.log_utils
    _log_utils = None


def _log(level: int, event: str, *, persist: bool = False, **fields: object) -> None:
    if _log_utils is None:
        return
    try:
        logger = _log_utils.get_service_logger("nvr")
        _log_utils.log_event(logger, level, event, persist=persist, **fields)
    except Exception:
        pass

FFPROBE = "/usr/bin/ffprobe" if os.name == "posix" else (shutil.which("ffprobe") or "ffprobe")
MAX_SECONDS = 600
MAX_RECORDINGS = 256
MAX_FRAGMENTS = 4096
MAX_MANIFEST = 1024 * 1024
JOB_IDLE = 1200
FULL_FILE_CACHE_MAX_SECONDS = 90.0
PREPARE_FAST_WAIT_SECONDS = 0.25


def _error(code, message, status=409):
    return SecurityBoundaryError(code, message, status)


def _fragments(text):
    """Read the finite, single-recording playlists produced by MiBee/FFmpeg."""
    if len(text.encode()) > MAX_MANIFEST:
        raise _error("NVR_PLAYLIST_LIMIT", "播放清单过大，请缩短时段")
    init, duration, offset = None, None, 0.0
    result = []
    for line in text.splitlines():
        if line.startswith('#EXT-X-MAP:'):
            match = re.search(r'URI="([^"]+)"', line)
            if not match:
                raise _error("NVR_PLAYLIST_UNAVAILABLE", "录像初始化信息不完整")
            init = match[1]
        elif line.startswith('#EXTINF:'):
            try:
                duration = float(line[8:].split(',')[0])
            except ValueError:
                raise _error("NVR_PLAYLIST_UNAVAILABLE", "录像分片时长无效") from None
            if not math.isfinite(duration) or not 0 < duration <= 86400 or offset > 86400:
                raise _error("NVR_PLAYLIST_UNAVAILABLE", "录像分片时长无效")
        elif line and not line.startswith('#'):
            if not init or duration is None or len(result) >= MAX_FRAGMENTS:
                raise _error("NVR_PLAYLIST_LIMIT", "录像分片信息不完整或过多")
            result.append((offset, duration, init, line))
            offset += duration
            duration = None
    if not result:
        raise _error("NVR_RECORDINGS_EMPTY", "该时段没有可播放的完整分片", 404)
    return result


def _select_fragments(fragments, source_start, job_start, job_end, previous_end, *, prefix=None, native_pattern=None):
    selected = []
    unread = False
    for offset, seconds, init, uri in fragments:
        a = source_start + timedelta(seconds=offset)
        b = source_start + timedelta(seconds=offset + seconds)
        # Keep a keyframe fragment containing any new footage. A few
        # milliseconds of clock overlap must not discard its entire
        # GOP; report the retained overlap rather than invent a gap.
        if a >= job_end:
            unread = True
            break
        if b <= job_start or (previous_end is not None and b <= previous_end):
            continue
        if prefix is not None:
            if not init.startswith(prefix) or not uri.startswith(prefix):
                raise _error('NVR_PLAYLIST_UNAVAILABLE', '录像分片来源发生变化')
            if not re.fullmatch(native_pattern, init[len(prefix):]) or not re.fullmatch(native_pattern, uri[len(prefix):]):
                raise _error('NVR_PLAYLIST_UNAVAILABLE', '录像分片地址无效')
        selected.append((offset, seconds, init, uri))
    return selected, unread


def _friendly(value):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', str(value)).strip(' .')[:80] or '摄像头'


def _publish(directory_fd, source, target):
    """Publish in the same anchored directory without overwriting any user file."""
    if os.name == 'posix':
        libc = ctypes.CDLL(None, use_errno=True)
        rename = getattr(libc, 'renameat2', None)
        if rename is not None:
            result = rename(directory_fd, os.fsencode(source), directory_fd, os.fsencode(target), 1)
            if result == 0:
                return
            error = ctypes.get_errno()
            if error not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
                raise OSError(error, os.strerror(error))
        # A hard-link publication also has no-replace semantics. If this pool
        # supports neither operation, fail explicitly instead of copying or
        # silently overwriting an existing archive.
        os.link(source, target, src_dir_fd=directory_fd, dst_dir_fd=directory_fd, follow_symlinks=False)
        os.unlink(source, dir_fd=directory_fd)
    else:
        raise _error('NVR_EXPORT_UNAVAILABLE', '此运行环境不支持安全发布导出文件', 503)


@dataclass
class _Job:
    key: str
    camera: str
    start: object
    end: object
    records: list
    export: bool
    continuous: bool
    created: float = field(default_factory=time.monotonic)
    touched: float = field(default_factory=time.monotonic)
    state: str = 'queued'
    refs: set = field(default_factory=set)
    cancel: threading.Event = field(default_factory=threading.Event)
    result: dict = field(default_factory=dict)
    assets: dict = field(default_factory=dict)
    directories: set = field(default_factory=set)
    sources: list = field(default_factory=list)
    playlist: str = ''
    export_identity: tuple | None = None
    failure: dict = field(default_factory=dict)
    done: threading.Event = field(default_factory=threading.Event)


class Preparations:
    def __init__(self, media):
        self.media = media
        self.lock = threading.RLock()
        self.jobs = {}
        self.refs = {}
        self.pending = queue.Queue(maxsize=4)
        self.closed = threading.Event()
        self.worker = None
        self._worker_busy = False

    def _expire(self):
        now = time.monotonic()
        for key, job in list(self.jobs.items()):
            if now - job.touched > JOB_IDLE or (not job.refs and job.state not in ('queued', 'running')):
                job.cancel.set()
                for ref in job.refs:
                    self.refs.pop(ref, None)
                self.jobs.pop(key, None)
                self._release(job)

    def _release(self, job):
        in_use = {directory for other in self.jobs.values() if other is not job and other.refs
                  and not other.cancel.is_set() for directory in other.directories}
        with self.media.renditions.lock:
            for directory in job.directories - in_use:
                self.media.renditions.leases.pop(directory, None)

    def _drop_cancelled_pending(self):
        # Callers hold self.lock, so no second producer can refill the queue
        # while we discard obsolete seeks. The worker may keep consuming.
        retained = []
        while True:
            try:
                job = self.pending.get_nowait()
            except queue.Empty:
                break
            self.pending.task_done()
            if job.cancel.is_set():
                job.state = 'cancelled'
                job.done.set()
            else:
                retained.append(job)
        for job in retained:
            self.pending.put_nowait(job)

    def prepare(self, body, *, export=False):
        from .nvr_media import _date_range, _iso, _utc
        self.media.require_history_engine(export=export)
        if not isinstance(body, dict) or not all(isinstance(body.get(k), str) for k in ('cameraId', 'from', 'to')):
            raise _error('INVALID_REQUEST', '需要摄像头及带时区的起止时间', 400)
        continuous = body.get('continuous', False)
        if type(continuous) is not bool or (continuous and export):
            raise _error('INVALID_REQUEST', '连续窗口仅适用于回看', 400)
        cam = body['cameraId']
        self.media._camera(cam)
        start, end = _date_range({k: [body[k]] for k in ('from', 'to')}, self.media._timezone())
        if (end - start).total_seconds() > MAX_SECONDS:
            raise _error('NVR_INVALID_RANGE', '每次请选择十分钟以内的录像', 400)
        records = []
        estimate = 0
        for rec in self.media._rows(cam, start, end):
            records.append(dict(rec))
            if len(records) > MAX_RECORDINGS:
                raise _error('NVR_PLAYLIST_LIMIT', '范围内录像过多，请缩短时段')
            seconds = (_utc(rec['ended_at']) - _utc(rec['started_at'])).total_seconds()
            overlap = (min(end, _utc(rec['ended_at'])) - max(start, _utc(rec['started_at']))).total_seconds()
            estimate += int(rec['file_size'] * min(1, max(0, overlap) / max(.001, seconds)))
        if not records:
            raise _error('NVR_RECORDINGS_EMPTY', '该时段没有已封口的录像', 404)
        if estimate * 2 > VOD_LIMIT:
            raise _error('NVR_CACHE_LIMIT', '所选录像超过准备预算，请缩短时段')
        root = self.media.engine.recording_root()
        identity = []
        for rec in records:
            path, info = self.media._path(rec, root)
            identity.append((rec['id'], str(path), media_identity(info), rec['started_at'], rec['ended_at']))
        key = hashlib.sha256(json.dumps([cam, _iso(start), _iso(end), export, continuous, identity]).encode()).hexdigest()
        with self.lock:
            self._expire()
            self._drop_cancelled_pending()
            if len(self.refs) >= 128:
                raise _error('NVR_MEDIA_BUSY', '播放请求过多，请先关闭不用的播放页')
            job = self.jobs.get(key)
            if job and job.state == 'ready':
                try:
                    if job.export:
                        self._check_export(job)
                    else:
                        for directory in job.directories:
                            self.media.renditions.pin(directory)
                except SecurityBoundaryError:
                    # An evicted rendition or a user-moved export must be
                    # recreated before returning another ready subscription.
                    job.cancel.set()
                    self._release(job)
            if not job or job.state in ('failed', 'cancelled') or job.cancel.is_set():
                if job:
                    for old_ref in job.refs:
                        self.refs.pop(old_ref, None)
                if job is None and len(self.jobs) >= 32:
                    raise _error('NVR_MEDIA_BUSY', '已有较多播放任务，请先关闭不用的播放页')
                job = _Job(key, cam, start, end, records, export, continuous)
                try:
                    self.pending.put_nowait(job)
                except queue.Full:
                    raise _error('NVR_MEDIA_BUSY', '录像准备队列已满，请稍后重试') from None
                self.jobs[key] = job
            ref = secrets.token_hex(16)
            job.refs.add(ref)
            job.touched = time.monotonic()
            self.refs[ref] = job
            if self.worker is None:
                self.worker = threading.Thread(target=self._work, name='nvr-prepare', daemon=True)
                self.worker.start()
            can_short_wait = job.state == 'queued' and not self._worker_busy
            if not can_short_wait:
                return self._response(ref, job)
        job.done.wait(timeout=PREPARE_FAST_WAIT_SECONDS)
        with self.lock:
            current = self.refs.get(ref)
            if current is None or current is not job:
                return {'jobId': ref, 'state': 'cancelled'}
            job.touched = time.monotonic()
            return self._response(ref, job)

    def _response(self, ref, job):
        from .nvr_media import _iso
        result = {'jobId': ref, 'state': job.state,
                  'requestedRange': {'from': _iso(job.start), 'to': _iso(job.end)}}
        if job.state == 'ready':
            result.update(job.result)
            if job.export:
                result['download'] = {**job.result['download'], 'browserDownloadUrl': f'media/prepared/{ref}/export.mp4?download=1'}
            else:
                result['mediaUrl'] = f'media/prepared/{ref}/index.m3u8'
        elif job.failure:
            result['error'] = job.failure
        return result

    def _job(self, ref):
        job = self.refs.get(ref)
        if job is None:
            raise _error('NVR_PREPARATION_MISSING', '播放准备已过期，请重新选择时段', 404)
        self.media._camera(job.camera)
        job.touched = time.monotonic()
        return job

    def status(self, ref):
        with self.lock:
            self._expire()
            job = self._job(ref)
            return self._response(ref, job)

    def cancel(self, ref):
        if not isinstance(ref, str) or not re.fullmatch(r'[a-f0-9]{32}', ref):
            raise _error('INVALID_REQUEST', '录像准备编号无效', 400)
        with self.lock:
            job = self.refs.pop(ref, None)
            if job:
                job.refs.discard(ref)
                if not job.refs:
                    job.cancel.set()
                    self._drop_cancelled_pending()
                    self._release(job)
            return {'jobId': ref, 'state': 'cancelled'}

    def _work(self):
        while not self.closed.is_set():
            try:
                job = self.pending.get(timeout=.5)
            except queue.Empty:
                continue
            timer = None
            with self.lock:
                self._worker_busy = True
            try:
                if job.cancel.is_set() or time.monotonic() - job.created > 30:
                    raise _error('NVR_MEDIA_BUSY', '录像准备已取消或排队超时')
                with self.lock:
                    job.state = 'running'
                timer = threading.Timer(180, job.cancel.set)
                timer.daemon = True
                timer.start()
                self._build(job)
                if job.cancel.is_set():
                    raise _error('NVR_PREPARATION_CANCELLED', '录像准备已取消或超时')
                with self.lock:
                    job.state = 'ready'
            except SecurityBoundaryError as exc:
                _log(logging.WARNING, "nvr_preparation_failed", code=exc.code, exc_type=type(exc).__name__)
                with self.lock:
                    job.state = 'cancelled' if job.cancel.is_set() else 'failed'
                    job.failure = {'code': exc.code, 'message': str(exc)}
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
                _log(
                    logging.WARNING,
                    "nvr_preparation_failed",
                    code="NVR_PREPARATION_FAILED",
                    exc_type=type(exc).__name__,
                )
                with self.lock:
                    job.state = 'failed'
                    job.failure = {'code': 'NVR_PREPARATION_FAILED', 'message': '录像准备失败，请检查源文件或缩短范围'}
            finally:
                if timer:
                    timer.cancel()
                with self.lock:
                    if job.state != 'ready':
                        self._release(job)
                    self._worker_busy = False
                    job.done.set()
                self.pending.task_done()

    def _build(self, job):
        from .nvr_media import _utc, _iso, inspect_original, VOD_NATIVE
        media = self.media
        media.history.require_tracked(job.records)
        root = media.engine.recording_root()
        periods, entries, clips = [], [], []
        cursor, previous_end, bytes_planned = 0.0, None, 0
        window_has_audio, resume_from = None, None
        unread_fragments = False
        with media._playlist_batch() as batch:
            window = deque()
            window_limit = batch.max_workers
            rec_iter = iter(job.records)
            input_exhausted = False
            audio_boundary_pending = False
            wave_has_audio = window_has_audio
            wave_has_entries = bool(entries)
            planned = bytes_planned

            def fill_window():
                nonlocal input_exhausted, audio_boundary_pending, wave_has_audio, wave_has_entries, planned
                while not input_exhausted and not audio_boundary_pending and len(window) < window_limit:
                    if job.cancel.is_set():
                        raise _error('NVR_PREPARATION_CANCELLED', '录像准备已取消')
                    try:
                        rec = next(rec_iter)
                    except StopIteration:
                        input_exhausted = True
                        break
                    try:
                        path, info = media._path(rec, root)
                        codec, _, _ = inspect_original(path, info)
                    except Exception as exc:
                        window.append((rec, None, None, None, None, None, None, None, None, None, exc, False))
                        input_exhausted = True
                        break
                    source_start, source_end = _utc(rec['started_at']), _utc(rec['ended_at'])
                    source_seconds = max(.001, (source_end - source_start).total_seconds())
                    if previous_end is not None and source_end <= previous_end:
                        continue
                    vod_mode = None if job.export else media._vod_mode('auto', codec)
                    full_bytes = int(info.st_size) * 2 + 1024 * 1024
                    can_full_cache_est = (
                        bool(vod_mode)
                        and planned + full_bytes <= VOD_LIMIT
                        and 8.0 <= source_seconds <= FULL_FILE_CACHE_MAX_SECONDS
                        and (job.end - source_start).total_seconds() >= 4.0
                    )
                    handle = None
                    if not can_full_cache_est:
                        handle = batch.submit(job.camera, rec, cancel=job.cancel)
                    else:
                        planned += full_bytes
                    is_audio_boundary = False
                    if job.continuous:
                        has_audio = codec is not None
                        if wave_has_entries and has_audio != wave_has_audio:
                            is_audio_boundary = True
                            audio_boundary_pending = True
                        else:
                            wave_has_audio = has_audio
                            wave_has_entries = True
                    window.append((
                        rec, path, info, codec, source_start, source_end,
                        source_seconds, vod_mode, full_bytes, handle, None, is_audio_boundary,
                    ))

            while True:
                fill_window()
                if not window:
                    break
                if job.cancel.is_set():
                    raise _error('NVR_PREPARATION_CANCELLED', '录像准备已取消')
                (
                    rec, path, info, codec, source_start, source_end,
                    source_seconds, vod_mode, full_bytes, handle, precheck_error, is_audio_boundary,
                ) = window.popleft()
                if precheck_error is not None:
                    raise precheck_error
                if is_audio_boundary:
                    audio_boundary_pending = False
                    wave_has_audio = window_has_audio
                    wave_has_entries = bool(entries)
                if previous_end is not None and source_end <= previous_end:
                    batch.discard(handle)
                    continue
                can_full_cache = (
                    bool(vod_mode)
                    and bytes_planned + full_bytes <= VOD_LIMIT
                    and 8.0 <= source_seconds <= FULL_FILE_CACHE_MAX_SECONDS
                    and (job.end - source_start).total_seconds() >= 4.0
                )
                directory = None
                if can_full_cache:
                    batch.discard(handle)
                    if job.continuous:
                        # hls.js needs a fresh MediaSource to switch between video
                        # alone and multiplexed audio/video. G.711 is rendered as AAC
                        # and has the same track layout as native AAC or Opus.
                        has_audio = codec is not None
                        if entries and has_audio != window_has_audio:
                            resume_from = _iso(max(previous_end, source_start))
                            break
                        window_has_audio = has_audio
                    directory = media.renditions.vod(
                        path, vod_mode, offset=0, duration=None,
                        source_seconds=source_seconds, cancel=job.cancel, expected=info,
                    )
                    with self.lock:
                        job.directories.add(directory)
                        media.renditions.extend_leases(job.directories)
                    all_cached = _fragments(media._read_manifest(directory))
                    selected, unread = _select_fragments(all_cached, source_start, job.start, job.end, previous_end)
                    unread_fragments |= unread
                    if not selected:
                        continue
                    offset = selected[0][0]
                    span = sum(f[1] for f in selected)
                    actual_start = source_start + timedelta(seconds=offset)
                    actual_end = min(source_end, actual_start + timedelta(seconds=span))
                    bytes_planned += full_bytes
                else:
                    if handle is None:
                        handle = batch.submit(job.camera, rec, cancel=job.cancel)
                    prefix, playlist = batch.wait(handle, cancel=job.cancel)
                    fragments = _fragments(playlist)
                    selected, unread = _select_fragments(
                        fragments, source_start, job.start, job.end, previous_end,
                        prefix=prefix, native_pattern=VOD_NATIVE,
                    )
                    unread_fragments |= unread
                    if not selected:
                        continue
                    offset = selected[0][0]
                    span = sum(f[1] for f in selected)
                    actual_start = source_start + timedelta(seconds=offset)
                    actual_end = min(source_end, actual_start + timedelta(seconds=span))
                    if job.continuous:
                        # hls.js needs a fresh MediaSource to switch between video
                        # alone and multiplexed audio/video. G.711 is rendered as AAC
                        # and has the same track layout as native AAC or Opus.
                        has_audio = codec is not None
                        if entries and has_audio != window_has_audio:
                            resume_from = _iso(max(previous_end, actual_start))
                            break
                        window_has_audio = has_audio
                    bytes_planned += int(info.st_size * min(1, span / source_seconds)) * 2 + 1024 * 1024
                    if bytes_planned > VOD_LIMIT:
                        raise _error('NVR_CACHE_LIMIT', '关键帧展开后的范围超过准备预算，请缩短时段')
                    if not job.export and vod_mode:
                        whole_file = len(selected) == len(fragments)
                        vod_offset = 0 if whole_file else offset
                        vod_duration = None if whole_file else span
                        directory = media.renditions.vod(
                            path, vod_mode, offset=vod_offset, duration=vod_duration,
                            source_seconds=source_seconds, cancel=job.cancel, expected=info,
                        )
                        with self.lock:
                            job.directories.add(directory)
                            media.renditions.extend_leases(job.directories)
                        selected = _fragments(media._read_manifest(directory))
                        span = sum(f[1] for f in selected)
                entry = {'recordingId': rec['id'], 'startTime': _iso(actual_start), 'endTime': _iso(actual_end),
                         'mediaStartSec': cursor, 'mediaEndSec': cursor + span}
                entry_index = len(entries)
                if periods:
                    periods.append('#EXT-X-DISCONTINUITY')
                periods.append('#EXT-X-PROGRAM-DATE-TIME:' + _iso(actual_start))
                last_init = None
                for _, seconds, init, uri in selected:
                    if directory is None:
                        init_url, uri_url = f'{entry_index}/{init[len(prefix):]}', f'{entry_index}/{uri[len(prefix):]}'
                        if not job.export:
                            job.assets[init_url] = (init, None)
                            job.assets[uri_url] = (uri, None)
                    else:
                        if not re.fullmatch(r'init\.mp4|seg\d+\.m4s', init) or not re.fullmatch(r'seg\d+\.m4s', uri):
                            raise _error('NVR_PLAYLIST_UNAVAILABLE', '转换分片地址无效')
                        init_url, uri_url = f'{entry_index}/{init}', f'{entry_index}/{uri}'
                        job.assets[init_url] = (directory / init, directory)
                        job.assets[uri_url] = (directory / uri, directory)
                    if init_url != last_init:
                        periods.append(f'#EXT-X-MAP:URI="{init_url}"')
                        last_init = init_url
                    periods.extend((f'#EXTINF:{seconds:.6f},', uri_url))
                entries.append(entry)
                clips.append((path, offset, (actual_end - actual_start).total_seconds(), info))
                job.sources.append((rec, media_identity(info)))
                cursor += span
                previous_end = max(previous_end, actual_end) if previous_end is not None else actual_end
        if not entries:
            raise _error('NVR_RECORDINGS_EMPTY', '该范围没有可播放的完整录像', 404)
        if len(periods) > MAX_FRAGMENTS * 4:
            raise _error('NVR_PLAYLIST_LIMIT', '播放范围分片过多')
        gaps, overlaps = [], []
        wall = job.start
        covered_end = None
        for entry in entries:
            a, b = _utc(entry['startTime']), _utc(entry['endTime'])
            if covered_end is not None and a < covered_end:
                overlaps.append({'startTime': _iso(a), 'endTime': _iso(min(b, covered_end))})
            if a > wall:
                gaps.append({'startTime': _iso(wall), 'endTime': _iso(min(a, job.end))})
            wall = max(wall, b)
            covered_end = max(covered_end, b) if covered_end is not None else b
        if resume_from is None and wall < job.end:
            gaps.append({'startTime': _iso(wall), 'endTime': _iso(job.end)})
        if job.continuous and resume_from is None and not unread_fragments:
            resume_from = media.history.exhausted_resume(job.camera, previous_end, job.end,
                                                        max(rec['ended_at'] for rec in job.records))
        job.result = {'actualRange': {'from': entries[0]['startTime'], 'to': entries[-1]['endTime']},
                      'entries': entries, 'gaps': gaps, 'overlaps': overlaps, 'durationSeconds': cursor}
        if resume_from is not None:
            job.result['resumeFrom'] = resume_from
        target = max(math.ceil(float(line[8:].rstrip(','))) for line in periods if line.startswith('#EXTINF:'))
        job.playlist = '\n'.join(['#EXTM3U', '#EXT-X-VERSION:7', '#EXT-X-PLAYLIST-TYPE:VOD',
            f'#EXT-X-TARGETDURATION:{target}', '#EXT-X-MEDIA-SEQUENCE:0', *periods, '#EXT-X-ENDLIST', ''])
        if len(job.playlist.encode()) > MAX_MANIFEST:
            raise _error('NVR_PLAYLIST_LIMIT', '播放清单超过上限')
        if job.export:
            job.result['download'] = self._export(job, clips, root)

    def _export(self, job, clips, root):
        from .nvr_media import _utc
        media, renditions = self.media, self.media.renditions
        rel = (root / 'NVR-Exports').relative_to(media.sandbox.data_root).as_posix()
        logical = f'{media.sandbox.default_logical_root}/{rel}'
        _, directory = media.sandbox.ensure_host_dir(logical)
        media.sandbox.assert_pool_space_available(VOD_LIMIT * 2)
        cache = renditions._cache()
        with renditions.lock:
            renditions._reserve(cache, VOD_LIMIT)
            work = Path(tempfile.mkdtemp(prefix='work-', dir=cache))
            renditions.working.add(work)
        directory_fd = None
        output_fd = None
        partial = '.export-' + secrets.token_hex(12) + '.partial'
        published = False
        try:
            with renditions.work_slot(job.cancel):
                signature = None
                for index, (source, offset, duration, expected) in enumerate(clips):
                    with open_regular(source) as stream:
                        inspect_mp4(stream, expected)
                        inherited = (stream.fileno(),)
                        args = renditions._base() + MOV_INPUT_OPTIONS + ['-ss', f'{offset:.6f}',
                            '-i', f'/proc/self/fd/{stream.fileno()}', '-t', f'{duration:.6f}',
                            '-map', '0:v:0', '-map', '0:a:0?', '-c:v', 'copy', '-c:a', 'aac',
                            '-threads:a', '1', '-b:a', '64k', '-f', 'mp4', f'part{index}.mp4']
                        renditions._run(args, work, VOD_LIMIT, 120, inherited, cancel=job.cancel)
                    fields = 'codec_name,codec_type,width,height,sample_rate,channels,time_base,extradata_hash'
                    command = [FFPROBE, '-v', 'error', *MOV_INPUT_OPTIONS, '-show_entries',
                               'stream=' + fields, '-show_data_hash', 'sha256', '-of', 'json', str(work / f'part{index}.mp4')]
                    probe = subprocess.run(limited_command(command), check=True, stdout=subprocess.PIPE,
                                           stderr=subprocess.DEVNULL, timeout=15)
                    current = json.loads(probe.stdout)['streams']
                    if signature is not None and current != signature:
                        raise _error('NVR_EXPORT_CODEC_CHANGE', '所选时段的编码或音轨发生变化，请分开导出')
                    signature = current
                (work / 'inputs.txt').write_text(''.join(f"file 'part{i}.mp4'\n" for i in range(len(clips))))
                directory_fd = _open_directory(directory)
                output_fd = os.open(partial, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=directory_fd)
                args = renditions._base()
                args[args.index('-n')] = '-y'
                args += ['-protocol_whitelist', 'file', '-f', 'concat', '-safe', '1', '-i', 'inputs.txt',
                         '-map', '0', '-c', 'copy', '-movflags', '+faststart', '-f', 'mp4', f'/proc/self/fd/{output_fd}']
                renditions._run(args, work, VOD_LIMIT, 120, (output_fd,), cancel=job.cancel, output_fd=output_fd)
                if os.fstat(output_fd).st_size > VOD_LIMIT:
                    raise _error('NVR_CACHE_LIMIT', '导出超过单次容量上限')
                owner = media.sandbox.data_owner_ids()
                if os.geteuid() == 0 and owner:
                    os.fchown(output_fd, *owner)
                os.fchmod(output_fd, 0o660)
                os.fsync(output_fd)
                if not os.path.samestat(os.fstat(output_fd), os.stat(partial, dir_fd=directory_fd, follow_symlinks=False)):
                    raise _error('NVR_EXPORT_CONFLICT', '导出目录发生变化')
                camera = media.engine.camera(job.camera)
                tz = media._timezone()
                start = _utc(job.result['actualRange']['from']).astimezone(tz)
                end = _utc(job.result['actualRange']['to']).astimezone(tz)
                end_name = end.strftime('%H-%M-%S' if start.date() == end.date() else '%Y-%m-%d_%H-%M-%S')
                stem = f"{start:%Y-%m-%d_%H-%M-%S}至{end_name}_{_friendly(camera.get('name', job.camera))}_UTC{start:%z}_导出"
                for index in range(1, 1000):
                    name = stem + ('' if index == 1 else f'_{index:02d}') + '.mp4'
                    try:
                        _publish(directory_fd, partial, name)
                        published = True
                        break
                    except FileExistsError:
                        continue
                if not published:
                    raise _error('NVR_EXPORT_CONFLICT', '同名导出过多，请整理导出目录')
                info = os.fstat(output_fd)
                job.assets['export.mp4'] = (directory / name, None)
                job.export_identity = media_identity(info)
                return {'filename': name, 'size': info.st_size, 'mimeType': 'video/mp4',
                        'mtime': int(info.st_mtime), 'fileServicePath': '/pool0/data/' +
                        (directory / name).relative_to(media.sandbox.data_root).as_posix()}
        finally:
            if output_fd is not None:
                os.close(output_fd)
            if directory_fd is not None:
                try:
                    if not published:
                        os.unlink(partial, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
                finally:
                    os.close(directory_fd)
            with renditions.lock:
                renditions.working.discard(work)
                shutil.rmtree(work, ignore_errors=True)

    def serve(self, handler, ref, asset):
        from .nvr_media import _manifest_response, _stream_file
        with self.lock:
            job = self._job(ref)
            if job.state != 'ready':
                raise _error('NVR_PREPARATION_PENDING', '录像尚未准备完成')
            manifest = asset == 'index.m3u8' and not job.export
            item = job.assets.get(asset)
            if not manifest and item is None:
                raise _error('NOT_FOUND', '分片不存在', 404)
            sources = list(job.sources) if manifest else ([] if job.export else [job.sources[int(asset.split('/')[0])]])
            directories = job.directories if manifest else ({item[1]} if item[1] else set())
            if job.directories:
                # Later originals in the same finite playback must survive
                # cache pressure while the viewer is reading earlier ones.
                self.media.renditions.extend_leases(job.directories)
        # Validate only the selected source for an asset, outside the job lock.
        # An independently published export survives normal source retention.
        if sources:
            self.media.require_history_engine()
            self.media.history.require_tracked(rec for rec, _ in sources)
            root = self.media.engine.recording_root()
            for rec, identity in sources:
                _, info = self.media._path(rec, root)
                if media_identity(info) != identity:
                    raise _error('NVR_PLAYLIST_UNAVAILABLE', '录像文件已发生变化，请重新选择时段')
        for directory in directories:
            self.media.renditions.pin(directory)
        if manifest:
            return _manifest_response(handler, job.playlist.splitlines())
        path, directory = item
        if job.export:
            return _stream_file(handler, path, 'video/mp4', True, expected=self._check_export(job))
        if directory is None:
            return self.media._relay(handler, path)
        return _stream_file(handler, path, 'video/mp4')

    def _check_export(self, job):
        path, _ = job.assets['export.mp4']
        logical = self.media.sandbox.default_logical_root + '/' + path.relative_to(self.media.sandbox.data_root).as_posix()
        self.media.sandbox.normalize_logical_and_host_path(logical)
        try:
            with open_regular(path) as stream:
                info = os.fstat(stream.fileno())
        except OSError:
            raise _error('NVR_EXPORT_MISSING', '导出文件已移动或删除', 404) from None
        if media_identity(info) != job.export_identity:
            raise _error('NVR_EXPORT_CONFLICT', '导出文件已发生变化')
        return info

    def locked_recording_ids(self):
        """Return recording IDs referenced by active or still-leased preparation jobs."""
        with self.lock:
            self._expire()
            locked = set()
            for job in self.jobs.values():
                if job.cancel.is_set():
                    continue
                if job.state in ('queued', 'running') or (job.state == 'ready' and job.refs):
                    for rec in job.records:
                        rec_id = rec.get('id') if isinstance(rec, dict) else None
                        if rec_id:
                            locked.add(rec_id)
            return locked

    def close(self):
        self.closed.set()
        with self.lock:
            for job in self.jobs.values():
                job.cancel.set()
        if self.worker is not None:
            self.worker.join(timeout=6)
