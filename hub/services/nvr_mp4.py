"""Bounded header inspection for finalized H.264/H.265 recordings."""

from collections import OrderedDict
import os
import stat
from threading import Lock

from shared.plugin_runtime.security import SecurityBoundaryError


MAX_BOXES = 2048
MAX_HEADER_BYTES = 64 * 1024
MAX_MOVIE_METADATA = 16 * 1024 * 1024
MAX_TABLE_ENTRIES = 2_000_000
_AUDIO = {b"alaw": "pcm_alaw", b"ulaw": "pcm_mulaw", b"mp4a": "aac", b"Opus": "opus",
          b"ac-3": "ac3", b"ec-3": "eac3", b"fLaC": "flac", b"lpcm": "lpcm"}
_VIDEO = {b"avc1": (b"avcC", 7), b"avc3": (b"avcC", 7),
          b"hvc1": (b"hvcC", 23), b"hev1": (b"hvcC", 23)}
_TABLE_WIDTH = {b"stts": 8, b"ctts": 8, b"stsc": 12, b"stss": 4, b"stco": 4, b"co64": 8}
_cache = OrderedDict()
_lock = Lock()


def media_identity(info):
    # Windows stat and fstat can report birth vs change time in st_ctime.
    stamp = getattr(info, "st_birthtime_ns", info.st_ctime_ns) if os.name == "nt" else info.st_ctime_ns
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, stamp


def _invalid():
    return SecurityBoundaryError("NVR_INVALID_RECORDING", "录像容器损坏、格式不受支持或元数据超出限制", 422)


def _changed():
    return SecurityBoundaryError("NVR_RECORDING_CHANGED", "录像文件已变更，请刷新后重试", 409)


class _Inspection:
    def __init__(self, stream):
        self.stream = stream
        self.boxes_left = MAX_BOXES
        self.bytes_left = MAX_HEADER_BYTES
        self.video = False
        self.audio = (None, None, None)

    def read(self, offset, amount, end):
        self.bytes_left -= amount
        if self.bytes_left < 0 or offset + amount > end:
            raise _invalid()
        self.stream.seek(offset)
        data = self.stream.read(amount)
        if len(data) != amount:
            raise _invalid()
        return data

    def boxes(self, start, end):
        while start < end:
            self.boxes_left -= 1
            if self.boxes_left < 0:
                raise _invalid()
            header = self.read(start, 8, end)
            size = int.from_bytes(header[:4], "big")
            body = start + 8
            if size == 1:
                size = int.from_bytes(self.read(body, 8, end), "big")
                body += 8
            elif size == 0:
                size = end - start
            limit = start + size
            if limit < body or limit > end:
                raise _invalid()
            yield header[4:], body, limit
            start = limit

    def descriptions(self, start, end):
        count = int.from_bytes(self.read(start + 4, 4, end), "big")
        if not 1 <= count <= 32:
            raise _invalid()
        for tag, body, limit in self.boxes(start + 8, end):
            count -= 1
            if tag in _VIDEO:
                dimensions = self.read(body + 24, 4, limit)
                if not all((int.from_bytes(dimensions[:2], "big"), int.from_bytes(dimensions[2:], "big"))):
                    raise _invalid()
                config, minimum = _VIDEO[tag]
                found = False
                for child, payload, stop in self.boxes(body + 78, limit):
                    if child == config:
                        found = self.read(payload, minimum, stop)[0] == 1
                if not found:
                    raise _invalid()
                self.video = True
            elif tag in _AUDIO and self.audio[0] is None:
                fields = self.read(body + 16, 12, limit)
                self.audio = (_AUDIO[tag], int.from_bytes(fields[8:], "big") >> 16, int.from_bytes(fields[:2], "big"))
        if count:
            raise _invalid()

    def sample_table(self, start, end):
        for tag, body, limit in self.boxes(start, end):
            if tag == b"stsd":
                self.descriptions(body, limit)
            elif tag in _TABLE_WIDTH or tag == b"stsz":
                if tag == b"stsz":
                    fields = self.read(body + 4, 8, limit)
                    width = 0 if int.from_bytes(fields[:4], "big") else 4
                    count = int.from_bytes(fields[4:], "big")
                    head = 12
                else:
                    width = _TABLE_WIDTH[tag]
                    count = int.from_bytes(self.read(body + 4, 4, limit), "big")
                    head = 8
                if count > MAX_TABLE_ENTRIES or width * count > limit - body - head:
                    raise _invalid()

    def movie(self, start, end, depth=0):
        needed = (b"trak", b"mdia", b"minf", b"stbl")[depth]
        for tag, body, limit in self.boxes(start, end):
            if tag == needed:
                if tag == b"stbl":
                    self.sample_table(body, limit)
                else:
                    self.movie(body, limit, depth + 1)

    def inspect(self, size):
        ftyp = movie = media = False
        for tag, body, limit in self.boxes(0, size):
            if tag == b"ftyp":
                ftyp = limit - body >= 8
            elif tag == b"moov":
                if movie or limit - body > MAX_MOVIE_METADATA:
                    raise _invalid()
                movie = True
                self.movie(body, limit)
            elif tag == b"mdat" and limit > body:
                media = True
        if not (ftyp and movie and media and self.video):
            raise _invalid()
        return self.audio


def inspect_mp4(stream, expected=None):
    """Verify the open descriptor against the observed recording and return audio metadata.

    Only box headers, sample descriptions and table counts are read. The same
    open description remains positioned for its caller, including on cache hits.
    """
    offset = stream.tell()
    try:
        info = os.fstat(stream.fileno())
        identity = media_identity(info)
        if expected is not None and identity != media_identity(expected):
            raise _changed()
        if not stat.S_ISREG(info.st_mode):
            raise _invalid()
        cache_key = (*identity, info.st_ctime_ns)
        with _lock:
            if cache_key in _cache:
                _cache.move_to_end(cache_key)
                return _cache[cache_key]
        audio = _Inspection(stream).inspect(info.st_size)
        after = os.fstat(stream.fileno())
        if (*media_identity(after), after.st_ctime_ns) != cache_key:
            raise _changed()
        with _lock:
            _cache[cache_key] = audio
            if len(_cache) > 512:
                _cache.popitem(last=False)
        return audio
    finally:
        stream.seek(offset)
