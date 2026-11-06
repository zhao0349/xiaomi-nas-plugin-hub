"""Cross-process locked read-modify-write coordinator for Xiaomi NAS .list registries."""

from __future__ import annotations

import contextlib
import json
import os
import time
from pathlib import Path
from typing import Any, Iterator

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


def atomic_write_json(target: Path, payload: Any, mode: int = 0o644) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.hub-{os.getpid()}.tmp")
    content = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with tmp_path.open("wb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.chmod(tmp_path, mode)
    except OSError:
        pass
    os.replace(tmp_path, target)
    try:
        os.chmod(target, mode)
    except OSError:
        pass


class RegistryCoordinator:
    """Serializes .list updates using /run/lock/minas-plugin-restore.lock and atomic rename."""

    def __init__(self, registry_path: Path, lock_path: Path) -> None:
        self.registry_path = registry_path
        self.lock_path = lock_path

    @contextlib.contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+b") as lock_file:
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
        if not self.registry_path.exists():
            return {}
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RegistryError(f"Cannot read plugin registry {self.registry_path}: {exc}") from exc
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

    def upsert_plugin(self, manifest: dict[str, Any], user_id: str) -> dict[str, Any]:
        with self._exclusive_lock():
            registry = self._read_unlocked()
            self.check_conflicts(registry, manifest["id"], manifest["pluginId"], manifest["port"])
            entry = self.build_entry(manifest, user_id)
            registry[manifest["id"]] = entry
            atomic_write_json(self.registry_path, registry)
            return entry

    def remove_plugin(self, plugin_key: str) -> bool:
        with self._exclusive_lock():
            registry = self._read_unlocked()
            existed = plugin_key in registry
            registry.pop(plugin_key, None)
            atomic_write_json(self.registry_path, registry)
            return existed

    def restore_plugin_entry(self, plugin_key: str, previous_entry: dict[str, Any] | None) -> None:
        """Roll back only the target plugin key under the exclusive lock, preserving other entries."""
        with self._exclusive_lock():
            if not self.registry_path.exists() and previous_entry is None:
                return
            registry = self._read_unlocked()
            if previous_entry is None:
                if plugin_key not in registry:
                    return
                registry.pop(plugin_key, None)
            else:
                registry[plugin_key] = previous_entry
            atomic_write_json(self.registry_path, registry)
