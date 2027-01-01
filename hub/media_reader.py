"""Open one approved local file as the NAS owner, never in the Hub's root process."""

import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import threading
import time


def parts(value):
    if not isinstance(value, str) or len(value) > 2048 or "\\" in value:
        raise ValueError
    segments = value.split("/")
    if any(s in ("", ".", "..") or any(ord(c) < 32 or ord(c) == 127 for c in s) for s in segments):
        raise ValueError
    return segments


def open_beneath(pool, owner, root, relative):
    """Check the mount and traverse every component without following links."""
    if len(parts(owner)) != 1 or not os.path.ismount(pool):
        raise PermissionError
    dirs = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(pool, dirs)
    try:
        pool_dev = os.fstat(fd).st_dev
        if pool_dev == pool.parent.stat().st_dev:
            raise PermissionError
        for name in [owner, "data", *parts(root)]:
            child = os.open(name, dirs, dir_fd=fd)
            os.close(fd)
            fd = child
            if os.fstat(fd).st_dev != pool_dev:
                raise PermissionError
        info = os.fstat(fd)
        root_key = [pool_dev, info.st_ino]
        if relative is not None:
            *folders, filename = parts(relative)
            for name in folders:
                child = os.open(name, dirs, dir_fd=fd)
                os.close(fd)
                fd = child
                if os.fstat(fd).st_dev != pool_dev:
                    raise PermissionError
            child = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_dev != pool_dev or not stat.S_ISREG(info.st_mode) or info.st_size < 1:
                raise PermissionError
        return root_key, os.dup(fd)
    finally:
        os.close(fd)


def serve(sock, pool, owner):
    if os.geteuid() == 0 or os.getegid() == 0:
        raise PermissionError
    sock.settimeout(60)
    while True:
        try:
            raw = sock.recv(16384)
        except TimeoutError:
            return
        if not raw:
            return
        try:
            root, relative = json.loads(raw)
            key, fd = open_beneath(pool, owner, root, relative)
        except (ValueError, OSError, TypeError):
            sock.send(b"null")
            continue
        try:
            socket.send_fds(sock, [json.dumps(key).encode()], [fd])
        finally:
            os.close(fd)


class OwnerReader:
    """One lazy worker per Hub, no fork or interpreter startup per Range."""

    def __init__(self):
        self.lock = threading.Lock()
        self.worker = self.sock = self.identity = None
        self.identity_cache = None

    def _stop(self):
        self.identity_cache = None
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        if self.worker is not None:
            if self.worker.poll() is None:
                self.worker.kill()
            self.worker.wait()
            self.worker = None

    def close(self):
        with self.lock:
            self._stop()

    def _resolve_owner_identity(self, pool, owner):
        from .security import resolve_data_owner_identity

        data_root = pool / owner / "data"
        st = os.lstat(data_root)
        cache_key = (pool, owner, st.st_dev, st.st_ino, st.st_uid, st.st_gid)
        now = time.monotonic()
        cached = self.identity_cache
        if cached is not None and cached[0] == cache_key and now < cached[2]:
            return cached[1]
        ids = resolve_data_owner_identity(data_root)
        if not ids or min(ids[:2]) <= 0:
            self.identity_cache = None
            raise PermissionError
        self.identity_cache = (cache_key, ids, now + 5.0)
        return ids

    def open(self, pool, owner, root, relative=None):
        parts(root)
        if relative is not None:
            parts(relative)
        if len(parts(owner)) != 1 or not pool.is_mount() or pool.is_symlink():
            raise PermissionError
        raw = json.dumps([root, relative], ensure_ascii=False).encode()
        if len(raw) > 16000:
            raise ValueError
        with self.lock:
            ids = self._resolve_owner_identity(pool, owner)
            identity = (pool, owner, ids)
            for attempt in range(2):
                try:
                    if self.worker is None or self.worker.poll() is not None or self.identity != identity:
                        self._stop()
                        uid, gid, groups = ids
                        self.sock, peer = socket.socketpair(type=socket.SOCK_SEQPACKET)
                        self.sock.settimeout(4)
                        with peer:
                            self.worker = subprocess.Popen(
                                [sys.executable, "-I", "-S", "-X", "utf8", str(Path(__file__).resolve()),
                                 str(peer.fileno()), str(pool), owner],
                                cwd="/",
                                user=uid, group=gid, extra_groups=groups, pass_fds=(peer.fileno(),),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            )
                        self.identity = identity
                    self.sock.sendall(raw)
                    data, fds, _, _ = socket.recv_fds(self.sock, 128, 1, socket.MSG_CMSG_CLOEXEC)
                    if not data:
                        raise BrokenPipeError
                    if not fds:
                        raise PermissionError
                    return json.loads(data), fds[0]
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    self._stop()
                    if attempt:
                        raise


if __name__ == "__main__":
    with socket.socket(fileno=int(sys.argv[1])) as channel:
        serve(channel, Path(sys.argv[2]), sys.argv[3])
