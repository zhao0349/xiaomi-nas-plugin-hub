"""Per-user DPAPI secret storage on Windows (with strict POSIX 0600 fallback for non-Windows tests)."""

from __future__ import annotations

import base64
import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path
from typing import Any

from .paths import atomic_write_bytes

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

    def __init__(self, secrets_file: Path) -> None:
        self.secrets_file = Path(secrets_file)

    def save_token(self, *, device_id: str, device_token: str) -> None:
        payload = json.dumps(
            {"v": 1, "deviceId": device_id, "deviceToken": device_token},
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
        atomic_write_bytes(self.secrets_file, wrapper, mode=0o600)

    def load_token(self, *, expected_device_id: str | None = None) -> str | None:
        if self.secrets_file.is_symlink() or not self.secrets_file.is_file():
            return None
        try:
            wrapper: dict[str, Any] = json.loads(self.secrets_file.read_text(encoding="utf-8"))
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
        tok = doc.get("deviceToken")
        return tok if isinstance(tok, str) and len(tok) >= 16 else None

    def clear_token(self) -> None:
        try:
            if not self.secrets_file.is_symlink():
                self.secrets_file.unlink(missing_ok=True)
        except OSError:
            pass
