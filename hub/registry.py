"""Cross-process locked read-modify-write coordinator for Xiaomi NAS .list registries."""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import stat
import time
from pathlib import Path
from typing import Any
from collections.abc import Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows local test fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]


class RegistryError(RuntimeError):
    """Raised when registry validation, conflict checks, or locking fails."""


def mkdir_traversable(dir_path: Path, mode: int = 0o755) -> None:
    missing: list[Path] = []
    curr = dir_path
    while not curr.exists() and not curr.is_symlink():
        missing.append(curr)
        if curr.parent == curr:
            break
        curr = curr.parent
    for new_dir in reversed(missing):
        new_dir.mkdir(mode=mode, exist_ok=True)
        try:
            os.chmod(new_dir, mode)
        except OSError:
            pass


def atomic_write_json(target: Path, payload: Any, mode: int = 0o644) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = os.lstat(target)
        if stat.S_ISLNK(existing.st_mode) or stat.S_ISDIR(existing.st_mode):
            raise RegistryError(f"Refusing to overwrite non-regular target: {target}")
    except FileNotFoundError:
        pass
    tmp_name = f".{target.name}.hub-{os.getpid()}-{secrets.token_hex(6)}.tmp"
    if len(tmp_name.encode("utf-8")) > 255:
        tmp_name = f".hub-{os.getpid()}-{secrets.token_hex(10)}.tmp"
    tmp_path = target.parent / tmp_name
    content = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    if hasattr(os, "O_BINARY"):
        flags |= getattr(os, "O_BINARY")
    fd = os.open(tmp_path, flags, mode)
    try:
        written = 0
        while written < len(content):
            n = os.write(fd, content[written:])
            if n <= 0:
                raise OSError("Short write while writing JSON file")
            written += n
        os.fsync(fd)
        if os.name != "nt" and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
    except Exception:
        os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise
    os.close(fd)
    try:
        if os.name == "nt":
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, target)
        if os.name == "nt":
            try:
                os.chmod(target, mode)
            except OSError:
                pass
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def is_official_system_app(record: dict[str, Any], info: dict[str, Any]) -> bool:
    raw = info["system"] if "system" in info else record.get("system")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw == 1
    if isinstance(raw, str):
        return raw.strip().lower() in {"true", "1", "yes", "on"}
    return False


class RegistryCoordinator:
    """Serializes .list updates using /run/lock/minas-plugin-restore.lock and atomic rename."""

    def __init__(self, registry_path: Path, lock_path: Path) -> None:
        self.registry_path = registry_path
        self.lock_path = lock_path

    @contextlib.contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        parent = self.lock_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        try:
            parent_lst = os.lstat(parent)
        except OSError as exc:
            raise RegistryError(f"Cannot inspect lock directory {parent}: {exc}") from exc
        if stat.S_ISLNK(parent_lst.st_mode) or not stat.S_ISDIR(parent_lst.st_mode):
            raise RegistryError(f"Refusing non-directory lock parent: {parent}")

        try:
            existing_lst = os.lstat(self.lock_path)
        except FileNotFoundError:
            existing_lst = None
        except OSError as exc:
            raise RegistryError(f"Cannot inspect lock file {self.lock_path}: {exc}") from exc
        if existing_lst is not None and (
            stat.S_ISLNK(existing_lst.st_mode) or not stat.S_ISREG(existing_lst.st_mode)
        ):
            raise RegistryError(f"Refusing non-regular lock file: {self.lock_path}")

        flags = (
            os.O_RDWR
            | os.O_CREAT
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            flags |= getattr(os, "O_BINARY")
        try:
            fd = os.open(self.lock_path, flags, 0o600)
        except OSError as exc:
            raise RegistryError(f"Cannot open lock file {self.lock_path}: {exc}") from exc
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise RegistryError(f"Refusing non-regular lock descriptor: {self.lock_path}")
        except Exception:
            os.close(fd)
            raise

        with os.fdopen(fd, "a+b") as lock_file:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            elif msvcrt is not None:
                lock_file.seek(0)
                if lock_file.tell() == 0:
                    lock_file.write(b"0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)

    def _read_unlocked(self) -> dict[str, Any]:
        try:
            lst = os.lstat(self.registry_path)
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise RegistryError(f"Cannot stat plugin registry {self.registry_path}: {exc}") from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            raise RegistryError(f"Refusing non-regular plugin registry {self.registry_path}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        if hasattr(os, "O_BINARY"):
            flags |= getattr(os, "O_BINARY")
        try:
            fd = os.open(self.registry_path, flags)
        except OSError as exc:
            raise RegistryError(f"Cannot read plugin registry {self.registry_path}: {exc}") from exc
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode) or (
                os.name != "nt" and (fst.st_ino != lst.st_ino or fst.st_dev != lst.st_dev)
            ):
                raise RegistryError(f"Refusing non-regular plugin registry {self.registry_path}")
            chunks: list[bytes] = []
            max_bytes = 16 * 1024 * 1024
            remaining = max_bytes + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) > max_bytes:
                raise RegistryError(f"Plugin registry {self.registry_path} exceeds size limit")
            data = json.loads(raw.decode("utf-8"))
        except RegistryError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RegistryError(f"Cannot read plugin registry {self.registry_path}: {exc}") from exc
        finally:
            os.close(fd)
        if not isinstance(data, dict):
            raise RegistryError("Xiaomi plugin registry must be a JSON object")
        return data

    def load(self) -> dict[str, Any]:
        with self._exclusive_lock():
            return self._read_unlocked()

    @staticmethod
    def check_conflicts(registry: dict[str, Any], plugin_key: str, plugin_id: int, port: int) -> None:
        for existing_key, entry in registry.items():
            if existing_key == plugin_key or not isinstance(entry, dict):
                continue
            info = entry.get("info")
            if not isinstance(info, dict):
                continue
            if str(info.get("id")) == str(plugin_id):
                raise RegistryError(f"Plugin numeric ID {plugin_id} is already used by {existing_key}")
            if str(info.get("port")) == str(port):
                raise RegistryError(f"Port {port} is already declared by {existing_key}")

    @staticmethod
    def build_entry(manifest: dict[str, Any], user_id: str) -> dict[str, Any]:
        now = int(time.time())
        raw = json.dumps(manifest["registry"], ensure_ascii=False)
        raw = raw.replace("__NAS_USER_ID__", user_id).replace("__NAS_UID__", user_id.lstrip("u"))
        record: dict[str, Any] = json.loads(raw)
        record.update({"status": "running", "install": True, "enable": True})
        info = record.setdefault("info", {})
        info.update(
            {
                "plugin": manifest["id"],
                "name": manifest["name"],
                "id": manifest["pluginId"],
                "version": manifest["version"],
                "port": str(manifest["port"]),
                "system": False,
                "type": "standard",
            }
        )
        record["timestamp"] = now
        record["changetime"] = now
        return record

    @staticmethod
    def _owned_entry(entry: Any, plugin_id: int) -> bool:
        info = entry.get("info") if isinstance(entry, dict) else None
        return (isinstance(info, dict) and str(info.get("id")) == str(plugin_id)
                and not is_official_system_app(entry, info))

    def publish_plugin(self, manifest: dict[str, Any], user_id: str, *, remove: bool,
                       expected: dict[str, Any] | None) -> tuple[dict | None, dict | None] | None:
        """Commit only the preflighted key, returning its before/after images for rollback."""
        key = manifest["id"]
        with self._exclusive_lock():
            registry = self._read_unlocked()
            previous = registry.get(key)
            if remove:
                if previous != expected or not self._owned_entry(previous, manifest["pluginId"]):
                    return None
                entry = None
                del registry[key]
            else:
                if previous != expected or (key in registry and not self._owned_entry(previous, manifest["pluginId"])):
                    raise RegistryError(f"Registry key {key} changed or belongs to another application")
                self.check_conflicts(registry, key, manifest["pluginId"], manifest["port"])
                entry = self.build_entry(manifest, user_id)
                registry[key] = entry
            atomic_write_json(self.registry_path, registry)
            return previous, entry

    def remove_plugin(self, plugin_key: str, *, expected_id: int | None = None) -> bool:
        with self._exclusive_lock():
            registry = self._read_unlocked()
            if plugin_key not in registry:
                return False
            if expected_id is not None and not self._owned_entry(registry[plugin_key], expected_id):
                return False
            del registry[plugin_key]
            atomic_write_json(self.registry_path, registry)
            return True

    def restore_plugin_entry(self, plugin_key: str, previous_entry: dict[str, Any] | None, *,
                             expected: dict[str, Any] | None) -> None:
        """Roll back only the target plugin key under the exclusive lock, preserving other entries."""
        with self._exclusive_lock():
            if not self.registry_path.exists() and not self.registry_path.is_symlink() and previous_entry is None:
                return
            registry = self._read_unlocked()
            if registry.get(plugin_key) != expected or (expected is None and plugin_key in registry):
                return  # Another writer owns the key now.
            if previous_entry is None:
                if plugin_key not in registry:
                    return
                registry.pop(plugin_key, None)
            else:
                registry[plugin_key] = previous_entry
            atomic_write_json(self.registry_path, registry)
