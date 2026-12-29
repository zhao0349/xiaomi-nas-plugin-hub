"""Per-user DPAPI secret storage on Windows (with strict POSIX 0600 fallback for non-Windows tests)."""

from __future__ import annotations

import base64
import ctypes
import json
import logging
import os
from ctypes import wintypes
from pathlib import Path
from typing import Any

from .paths import atomic_write_bytes, is_reparse_or_symlink

_ENTROPY = b"xiaomi-nas-pcbackup-dpapi-v1"
# Preserve Current-User scope (never CRYPTPROTECT_LOCAL_MACHINE = 0x4).
# Non-interactive sync must never open credential UI.
_DPAPI_USER_SCOPE_FLAGS = 0x1  # CRYPTPROTECT_UI_FORBIDDEN


class SecretsStoreError(RuntimeError):
    """Raised when companion token storage or DPAPI decryption fails."""


if os.name == "nt":

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
        ]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def dpapi_protect_bytes(plaintext: bytes) -> bytes:
    if os.name != "nt":
        raise SecretsStoreError("DPAPI is only available on Windows")
    in_buf = (ctypes.c_ubyte * len(plaintext)).from_buffer_copy(plaintext)
    ent_buf = (ctypes.c_ubyte * len(_ENTROPY)).from_buffer_copy(_ENTROPY)
    in_blob = _DATA_BLOB(len(plaintext), in_buf)
    ent_blob = _DATA_BLOB(len(_ENTROPY), ent_buf)
    out_blob = _DATA_BLOB()
    ok = _crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "XiaomiNASPCBackupToken",
        ctypes.byref(ent_blob),
        None,
        None,
        _DPAPI_USER_SCOPE_FLAGS,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise SecretsStoreError(f"CryptProtectData failed: err={ctypes.get_last_error()}")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _kernel32.LocalFree(out_blob.pbData)


def dpapi_unprotect_bytes(ciphertext: bytes) -> bytes:
    if os.name != "nt":
        raise SecretsStoreError("DPAPI is only available on Windows")
    in_buf = (ctypes.c_ubyte * len(ciphertext)).from_buffer_copy(ciphertext)
    ent_buf = (ctypes.c_ubyte * len(_ENTROPY)).from_buffer_copy(_ENTROPY)
    in_blob = _DATA_BLOB(len(ciphertext), in_buf)
    ent_blob = _DATA_BLOB(len(_ENTROPY), ent_buf)
    out_blob = _DATA_BLOB()
    ok = _crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        _DPAPI_USER_SCOPE_FLAGS,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise SecretsStoreError(f"CryptUnprotectData failed: err={ctypes.get_last_error()}")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _kernel32.LocalFree(out_blob.pbData)


class SecretsStore:
    """Stores ONLY the scoped PC Backup companion device token (never Hub passwords)."""

    def __init__(self, secrets_file: Path, *, logger: logging.Logger | None = None) -> None:
        self.logger = logger or logging.getLogger(__name__)
        self.secrets_file = Path(secrets_file)
        self.pending = self.secrets_file.with_suffix(".pending.dpapi")

    def save_token(self, *, device_id: str, device_token: str, revision: str = "") -> None:
        payload = json.dumps(
            {"v": 1, "deviceId": device_id, "deviceToken": device_token, "revision": revision},
            separators=(",", ":"),
        ).encode("utf-8")
        if os.name == "nt":
            protected = dpapi_protect_bytes(payload)
            wrapper = json.dumps(
                {"scheme": "win-dpapi-user", "blob": base64.b64encode(protected).decode("ascii")},
                separators=(",", ":"),
            ).encode("utf-8")
        else:
            wrapper = json.dumps(
                {"scheme": "posix-private-0600", "blob": base64.b64encode(payload).decode("ascii")},
                separators=(",", ":"),
            ).encode("utf-8")
        atomic_write_bytes(self.pending if revision else self.secrets_file, wrapper, mode=0o600)

    def promote_pending(self) -> None:
        os.replace(self.pending, self.secrets_file)

    def protect_current(self, device_id: str, revision: str) -> None:
        # Recover a committed token still in staging before reusing that slot.
        if not revision:
            return
        try:
            self.pending.lstat()
        except FileNotFoundError:
            return
        if self._read_token(self.secrets_file, device_id, revision) is not None:
            return  # An unrelated, incomplete staging file can safely be replaced.
        if self._read_token(self.pending, device_id, revision) is None:
            raise SecretsStoreError("Cannot verify the current credential before replacing its staging file")
        self.promote_pending()

    def load_token(self, *, expected_device_id: str | None = None, revision: str | None = None) -> str | None:
        if revision:
            # Read staging first: if promotion races this read the new value is now at the main path.
            pending = self._read_token(self.pending, expected_device_id, revision)
            if pending is not None:
                return pending
        return self._read_token(self.secrets_file, expected_device_id, revision)

    def _read_token(self, path: Path, expected_device_id: str | None, revision: str | None) -> str | None:
        if is_reparse_or_symlink(path) or not path.is_file():
            return None
        try:
            wrapper: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(wrapper, dict):
            return None
        scheme = wrapper.get("scheme")
        raw_blob = wrapper.get("blob")
        if not isinstance(raw_blob, str):
            return None
        try:
            blob_bytes = base64.b64decode(raw_blob, validate=True)
            if os.name == "nt":
                if scheme != "win-dpapi-user":
                    return None
                plaintext = dpapi_unprotect_bytes(blob_bytes)
            else:
                if scheme != "posix-private-0600":
                    return None
                plaintext = blob_bytes
            doc = json.loads(plaintext.decode("utf-8"))
        except Exception:
            return None
        if not isinstance(doc, dict):
            return None
        if expected_device_id and doc.get("deviceId") != expected_device_id:
            return None
        if revision is not None and revision != doc.get("revision", ""):
            return None
        tok = doc.get("deviceToken")
        return tok if isinstance(tok, str) and len(tok) >= 16 else None

    def clear_token(self) -> None:
        for slot, path in (("pending", self.pending), ("current", self.secrets_file)):
            try:
                st = path.lstat()
                if is_reparse_or_symlink(path, st):
                    self.logger.warning("Skipped linked companion credential (%s slot)", slot)
                    continue
                path.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                # Config is already unpaired. Report the residue without paths or token data.
                self.logger.warning("Unable to clear companion credential (%s slot, %s)", slot, type(exc).__name__)
