"""Native OS single-instance guard & window activation (zero HTTP listening ports)."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
from typing import Any

from . import APP_KEY

ERROR_ALREADY_EXISTS = 183
ACTIVATION_EVENT_NAME = f"Local\\{APP_KEY}_ActivateEvent"
MUTEX_NAME = f"Local\\{APP_KEY}_SingletonMutex"


class SingleInstanceGuard:
    """Ensures only one GUI companion instance runs at a time without opening any TCP/HTTP port."""

    def __init__(self, lock_file: Path) -> None:
        self.lock_file = Path(lock_file)
        self._mutex_handle: Any = None
        self._activate_event: Any = None
        self._posix_fd: int | None = None
        self.acquired = False

    def acquire(self) -> bool:
        if os.name == "nt":
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
            if not handle:
                return True
            last_err = kernel32.GetLastError()
            if last_err == ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                self._signal_existing_windows_instance()
                self.acquired = False
                return False
            self._mutex_handle = handle
            self._activate_event = kernel32.CreateEventW(None, False, False, ACTIVATION_EVENT_NAME)
            self.acquired = True
            return True

        import fcntl

        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            self.acquired = False
            return False
        self._posix_fd = fd
        self.acquired = True
        return True

    def _signal_existing_windows_instance(self) -> None:
        if os.name != "nt":
            return
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            ev = kernel32.OpenEventW(0x0002, False, ACTIVATION_EVENT_NAME)
            if ev:
                kernel32.SetEvent(ev)
                kernel32.CloseHandle(ev)
        except Exception:
            pass

    def poll_activation_signal(self) -> bool:
        if os.name != "nt" or not self._activate_event:
            return False
        try:
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            res = kernel32.WaitForSingleObject(self._activate_event, 0)
            return res == 0
        except Exception:
            return False

    def release(self) -> None:
        if os.name == "nt":
            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            if self._activate_event:
                try:
                    kernel32.CloseHandle(self._activate_event)
                except Exception:
                    pass
                self._activate_event = None
            if self._mutex_handle:
                try:
                    kernel32.CloseHandle(self._mutex_handle)
                except Exception:
                    pass
                self._mutex_handle = None
        elif self._posix_fd is not None:
            try:
                import fcntl

                fcntl.flock(self._posix_fd, fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                os.close(self._posix_fd)
            except Exception:
                pass
            self._posix_fd = None
        self.acquired = False
