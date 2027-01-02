"""Shared owner-scoped external data pool sandbox."""

from __future__ import annotations

import contextlib
import errno
import re
import shutil
from collections.abc import Callable
import os
import stat
from http import HTTPStatus
from pathlib import Path, PurePosixPath

try:
    import grp
    import pwd
except ImportError:  # pragma: no cover - Windows
    grp = None  # type: ignore[assignment]
    pwd = None  # type: ignore[assignment]

from .errors import SecurityBoundaryError
from .private_io import (
    WINDOWS_FORBIDDEN_NAME_CHARS_RE,
    WINDOWS_RESERVED_DEVICE_NAMES,
    ensure_private_dir,
    FORBIDDEN_SYSTEM_PREFIXES,
    RESERVED_INTERNAL_DIR_NAMES,
    validate_subfolder_name,
)

def resolve_data_owner_ids(data_root: Path) -> tuple[int, int] | None:
    """Resolve the NAS login that owns user files. The sticky data root belongs to nassys."""
    if pwd is None:
        return None
    try:
        account = pwd.getpwnam(data_root.parent.name)
        root = data_root.lstat()
    except (KeyError, OSError):
        return None
    if stat.S_ISDIR(root.st_mode) and account.pw_uid > 0 and account.pw_gid == root.st_gid > 0:
        return account.pw_uid, account.pw_gid
    return None


def resolve_data_owner_identity(data_root: Path) -> tuple[int, int, list[int]] | None:
    """Include the NAS login's supplementary groups needed to traverse the pool."""
    ids = resolve_data_owner_ids(data_root)
    if ids is None or pwd is None:
        return None
    uid, gid = ids
    try:
        login = pwd.getpwuid(uid)
        return uid, gid, os.getgrouplist(login.pw_name, gid)
    except (KeyError, OSError):
        return None


class DataPoolSandbox:
    """Anchors all user-configurable NAS business directories inside /nas/pool0/<owner>/data.

    On Xiaomi NAS, `/nas/pool0/<owner>/data` holds regular owner files and user-created folders,
    while `/nas/pool0/<owner>/bak` is managed by firmware RAID1 dynamic backup. Hard-blocks `..`,
    NUL bytes, Windows drive letters, symlinks escaping the owner data root, `/nas/pool0/<owner>/bak`,
    cross-owner pool directories, and any host system or plugin partition paths.
    """

    DEFAULT_MAX_POOL_RESERVE_BYTES = 256 * 1024 * 1024
    STAGING_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}(?:/[A-Za-z0-9._-]{1,64})*$")

    def __init__(
        self,
        pool_mount: Path,
        owner_id: str,
        *,
        require_ready: bool = False,
        require_mount: bool = False,
        mount_checker: Callable[[Path], bool] = os.path.ismount,
        free_space_reader: Callable[[Path], tuple[int, int] | None] | None = None,
        min_free_reserve_bytes: int | None = None,
    ) -> None:
        cleaned_owner = owner_id.strip()
        if not cleaned_owner or not re.fullmatch(r"u?[0-9A-Za-z_-]+", cleaned_owner):
            raise ValueError(f"Invalid owner_id for DataPoolSandbox: {owner_id!r}")
        self.owner_id = cleaned_owner if cleaned_owner.startswith("u") else f"u{cleaned_owner}"
        self.uid_num = self.owner_id.lstrip("u")
        self._raw_pool_mount = Path(os.path.abspath(os.fspath(pool_mount)))
        self.require_ready = bool(require_ready)
        self.require_mount = bool(require_mount)
        self.mount_checker = mount_checker
        self._free_space_reader = free_space_reader
        self.min_free_reserve_bytes = min_free_reserve_bytes
        self.pool_mount = self._raw_pool_mount.resolve()
        self.owner_root = self.pool_mount / self.owner_id
        self.data_root = self.owner_root / "data"
        self.backup_root = self.owner_root / "bak"

    @property
    def default_logical_root(self) -> str:
        return f"/nas/pool0/{self.owner_id}/data"

    def ensure_pool_ready(self) -> None:
        try:
            lst = os.lstat(self._raw_pool_mount)
        except OSError as exc:
            raise SecurityBoundaryError(
                "DATA_POOL_NOT_READY",
                "外挂存储数据池尚未挂载或路径不存在，任务保留待执行状态",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise SecurityBoundaryError(
                "DATA_POOL_NOT_READY",
                "外挂存储数据池挂载点状态异常",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
        if self.require_mount and not self.mount_checker(self._raw_pool_mount):
            raise SecurityBoundaryError(
                "DATA_POOL_NOT_READY",
                "外挂存储数据池尚未完成文件系统挂载，拒绝写入挂载点底层目录",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
        self.pool_mount = self._raw_pool_mount.resolve()
        self.owner_root = self.pool_mount / self.owner_id
        self.data_root = self.owner_root / "data"
        self.backup_root = self.owner_root / "bak"
        self._verify_no_symlink_escape(self.data_root)

    def is_pool_ready(self) -> bool:
        try:
            self.ensure_pool_ready()
            return True
        except SecurityBoundaryError:
            return False

    def data_owner_ids(self) -> tuple[int, int] | None:
        owner_ids = resolve_data_owner_ids(self.data_root)
        if owner_ids is None and self.require_mount and os.name == "posix":
            raise SecurityBoundaryError(
                "DATA_POOL_OWNER_UNKNOWN",
                "无法确认数据目录对应的机主账户与属组",
                int(HTTPStatus.CONFLICT),
            )
        return owner_ids

    def _assert_no_case_insensitive_conflict(self, parent_host: Path, name: str) -> None:
        try:
            parent_lst = os.lstat(parent_host)
        except OSError:
            return
        if stat.S_ISLNK(parent_lst.st_mode) or not stat.S_ISDIR(parent_lst.st_mode):
            return
        name_lower = name.lower()
        name_casefold = name.casefold()
        exact_found = False
        conflict_name: str | None = None
        try:
            with os.scandir(parent_host) as it:
                for entry in it:
                    ename = entry.name
                    if ename == name:
                        exact_found = True
                        break
                    if conflict_name is None and (
                        ename.lower() == name_lower or ename.casefold() == name_casefold
                    ):
                        conflict_name = ename
        except OSError:
            return
        if not exact_found and conflict_name is not None:
            raise SecurityBoundaryError(
                "SUBFOLDER_CASE_CONFLICT",
                f"当前目录下已存在仅大小写不同的同名项目「{conflict_name}」，为兼容 Windows/SMB 已拒绝创建",
                int(HTTPStatus.CONFLICT),
            )

    def _extract_requested_data_parts(self, raw_path: str) -> tuple[str, ...]:
        raw_parts = [seg for seg in raw_path.split("/") if seg != ""]
        canonical_input = "/" + "/".join(raw_parts)
        for prefix in (
            f"/nas/pool0/{self.owner_id}/data",
            f"/nas/pool0/{self.uid_num}/data",
        ):
            if canonical_input == prefix:
                return ()
            if canonical_input.startswith(prefix + "/"):
                return PurePosixPath(canonical_input[len(prefix) + 1 :]).parts
        return ()

    def _mkdir_segments_below_pool(
        self,
        resolved_target: Path,
        *,
        validate_new_segments: bool = False,
        requested_data_parts: tuple[str, ...] | None = None,
    ) -> None:
        try:
            mount_lst = os.lstat(self._raw_pool_mount)
            resolved_mount_lst = os.lstat(self.pool_mount)
        except OSError as exc:
            raise SecurityBoundaryError(
                "DATA_POOL_NOT_READY",
                "外挂存储数据池挂载点状态异常",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc
        if (
            stat.S_ISLNK(mount_lst.st_mode)
            or not stat.S_ISDIR(mount_lst.st_mode)
            or stat.S_ISLNK(resolved_mount_lst.st_mode)
            or not stat.S_ISDIR(resolved_mount_lst.st_mode)
        ):
            raise SecurityBoundaryError(
                "SYMLINK_ESCAPE_DENIED",
                "数据池挂载点不允许为符号链接或非常规目录",
            )
        self._verify_no_symlink_escape(resolved_target)
        try:
            resolved_target.relative_to(self.data_root)
        except ValueError as exc:
            raise SecurityBoundaryError(
                "OUTSIDE_DATA_POOL",
                f"业务目录必须位于机主常规数据目录 {self.default_logical_root} 内",
            ) from exc
        if validate_new_segments:
            data_rel_parts = (
                requested_data_parts
                if requested_data_parts is not None
                else resolved_target.relative_to(self.data_root).parts
            )
            probe = self.data_root
            existing_prefix = True
            for seg in data_rel_parts:
                if existing_prefix:
                    next_probe = probe / seg
                    try:
                        seg_lst = os.lstat(next_probe)
                    except OSError:
                        existing_prefix = False
                    else:
                        self._assert_no_case_insensitive_conflict(probe, seg)
                        if stat.S_ISLNK(seg_lst.st_mode) or not stat.S_ISDIR(seg_lst.st_mode):
                            break
                        probe = next_probe
                        continue
                validate_subfolder_name(seg)
                self._assert_no_case_insensitive_conflict(probe, seg)
                probe = probe / seg
        # On a real mounted pool the firmware owns owner/data initialization.
        # Resolve its owner before creating *any* path components.
        if self.require_mount and os.name == "posix" and os.geteuid() == 0:
            self.data_owner_ids()
        rel_parts = resolved_target.relative_to(self.pool_mount).parts
        curr = self.pool_mount
        for seg in rel_parts:
            curr = curr / seg
            try:
                lst = os.lstat(curr)
            except FileNotFoundError:
                owner_ids = None
                if os.name == "posix" and os.geteuid() == 0 and self.data_root in curr.parents:
                    owner_ids = self.data_owner_ids()
                created_here = False
                try:
                    curr.mkdir(mode=0o755)
                    created_here = True
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise SecurityBoundaryError(
                        "DATA_POOL_WRITE_FAILED",
                        "无法在机主数据池中创建目标子目录",
                        int(HTTPStatus.SERVICE_UNAVAILABLE),
                    ) from exc
                try:
                    lst = os.lstat(curr)
                except OSError as exc:
                    raise SecurityBoundaryError(
                        "DATA_POOL_WRITE_FAILED",
                        "创建后无法安全校验数据池子目录状态",
                        int(HTTPStatus.SERVICE_UNAVAILABLE),
                    ) from exc
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                    raise SecurityBoundaryError(
                        "SYMLINK_ESCAPE_DENIED",
                        "数据池子目录包含符号链接或非常规目录节点",
                    )
                if created_here:
                    if owner_ids is not None:
                        try:
                            fd = os.open(curr, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                            try:
                                os.fchmod(fd, 0o770)
                                os.fchown(fd, *owner_ids)
                            finally:
                                os.close(fd)
                        except OSError as exc:
                            with contextlib.suppress(OSError):
                                if os.path.samestat(lst, curr.lstat()):
                                    curr.rmdir()
                            raise SecurityBoundaryError(
                                "DATA_POOL_WRITE_FAILED",
                                "无法为新目录设置机主权限",
                                int(HTTPStatus.SERVICE_UNAVAILABLE),
                            ) from exc
                    else:
                        try:
                            os.chmod(curr, 0o755)
                        except OSError:
                            pass
            except OSError as exc:
                raise SecurityBoundaryError(
                    "DATA_POOL_WRITE_FAILED",
                    "无法安全检查数据池子目录状态",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                ) from exc
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                raise SecurityBoundaryError(
                    "SYMLINK_ESCAPE_DENIED",
                    "数据池子目录包含符号链接或非常规目录节点",
                )
        try:
            final_data_root = self.data_root.resolve(strict=True)
            final_target = resolved_target.resolve(strict=True)
            final_target.relative_to(final_data_root)
        except (OSError, ValueError) as exc:
            raise SecurityBoundaryError(
                "SYMLINK_ESCAPE_DENIED",
                "检测到数据池目标目录越界逃逸出机主数据目录",
            ) from exc

    def ensure_host_dir(
        self,
        raw_path: str,
        *,
        validate_new_segments: bool = True,
    ) -> tuple[str, Path]:
        self.normalize_logical_and_host_path(raw_path)
        self.ensure_pool_ready()
        logical, resolved = self.normalize_logical_and_host_path(raw_path)
        requested_parts = (
            self._extract_requested_data_parts(raw_path)
            if validate_new_segments
            else None
        )
        self._mkdir_segments_below_pool(
            resolved,
            validate_new_segments=validate_new_segments,
            requested_data_parts=requested_parts,
        )
        return logical, resolved

    def require_existing_host_dir(self, raw_path: str) -> tuple[str, Path]:
        self.normalize_logical_and_host_path(raw_path)
        self.ensure_pool_ready()
        logical, resolved = self.normalize_logical_and_host_path(raw_path)
        try:
            lst = os.lstat(resolved)
        except FileNotFoundError as exc:
            raise SecurityBoundaryError(
                "SOURCE_DIR_MISSING",
                f"NAS 源目录不存在或已被改名 ({logical})，请恢复原目录，或删除该任务后使用新目录重建",
                int(HTTPStatus.CONFLICT),
            ) from exc
        except OSError as exc:
            raise SecurityBoundaryError(
                "SOURCE_DIR_UNREADABLE",
                f"无法读取 NAS 源目录 ({logical})",
                int(HTTPStatus.CONFLICT),
            ) from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise SecurityBoundaryError(
                "SOURCE_DIR_MISSING",
                f"NAS 源路径不是有效常规目录 ({logical})",
                int(HTTPStatus.CONFLICT),
            )
        try:
            with os.scandir(resolved):
                pass
        except OSError as exc:
            raise SecurityBoundaryError(
                "SOURCE_DIR_UNREADABLE",
                f"无法读取 NAS 源目录 ({logical})，请检查并恢复读取权限，或删除该任务后使用新目录重建",
                int(HTTPStatus.CONFLICT),
            ) from exc
        return logical, resolved

    def pool_staging_dir(self, namespace: str) -> Path:
        cleaned_ns = (namespace or "").strip().strip("/")
        if (
            not cleaned_ns
            or not self.STAGING_NAMESPACE_RE.fullmatch(cleaned_ns)
            or any(seg in (".", "..") for seg in cleaned_ns.split("/"))
        ):
            raise ValueError(f"Invalid pool staging namespace: {namespace!r}")
        return self.pool_mount / ".xiaomi-plugin-hub-staging" / self.owner_id / Path(*cleaned_ns.split("/"))

    def ensure_pool_staging_dir(self, namespace: str, mode: int = 0o700) -> Path:
        self.pool_staging_dir(namespace)
        self.ensure_pool_ready()
        target = self.pool_staging_dir(namespace)
        self._verify_no_symlink_escape(target)
        staging_top = ensure_private_dir(self.pool_mount / ".xiaomi-plugin-hub-staging", mode=mode)
        curr = ensure_private_dir(staging_top / self.owner_id, mode=mode)
        cleaned_ns = namespace.strip().strip("/")
        for seg in cleaned_ns.split("/"):
            curr = ensure_private_dir(curr / seg, mode=mode)
        return curr

    def ensure_staging_dir(self, namespace: str, mode: int = 0o700) -> Path:
        """Create and return an owner-private staging directory on the external data pool (never /data eMMC)."""
        return self.ensure_pool_staging_dir(namespace, mode=mode)

    def _query_pool_space(self) -> tuple[int, int] | None:
        probe = self.owner_root
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        if self._free_space_reader is not None:
            return self._free_space_reader(probe)
        try:
            usage = shutil.disk_usage(probe)
            return int(usage.total), int(usage.free)
        except OSError:
            return None

    def assert_pool_space_available(self, needed_bytes: int = 0) -> None:
        """Guard against exhausting the external pool during large uploads/downloads."""
        space = self._query_pool_space()
        if space is None:
            return
        total_bytes, free_bytes = space
        reserve = (
            max(0, int(self.min_free_reserve_bytes))
            if self.min_free_reserve_bytes is not None
            else min(self.DEFAULT_MAX_POOL_RESERVE_BYTES, max(0, int(total_bytes) // 20))
        )
        required = max(0, int(needed_bytes)) + reserve
        if int(free_bytes) < required:
            raise SecurityBoundaryError(
                "INSUFFICIENT_POOL_STORAGE",
                "外挂数据池剩余可用空间不足（已保留安全余量），已拒绝继续写入",
                int(HTTPStatus.INSUFFICIENT_STORAGE),
            )

    def verify_existing_pool_staging_dir(self, namespace: str) -> Path | None:
        """Read-only component-by-component check of `<pool_mount>/.xiaomi-plugin-hub-staging/<owner>/<namespace>`.

        Returns the verified `Path` when all components exist as regular non-symlink directories,
        `None` when the staging tree is cleanly absent on the mounted pool, or raises
        `SecurityBoundaryError` when the pool is not ready or any component is a symlink / non-directory.
        """
        self.pool_staging_dir(namespace)
        self.ensure_pool_ready()
        target = self.pool_staging_dir(namespace)
        rel = target.relative_to(self.pool_mount)
        curr = self.pool_mount
        for part in rel.parts:
            curr = curr / part
            try:
                lst = os.lstat(curr)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise SecurityBoundaryError(
                    "STAGING_UNREADABLE",
                    "无法安全核验外挂池暂存目录状态",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                ) from exc
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                raise SecurityBoundaryError(
                    "SYMLINK_ESCAPE_DENIED",
                    "外挂池暂存目录组件不允许为符号链接或非常规目录",
                )
        return target

    def normalize_logical_and_host_path(self, raw_path: str) -> tuple[str, Path]:
        """Validate a frontend NAS path and return `(canonical_logical_path, resolved_host_path)`."""
        if not isinstance(raw_path, str):
            raise SecurityBoundaryError("INVALID_PATH", "目录路径必须为字符串", int(HTTPStatus.BAD_REQUEST))
        if (
            not raw_path
            or not raw_path.strip()
            or "\x00" in raw_path
            or "\\" in raw_path
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path)
        ):
            raise SecurityBoundaryError("INVALID_PATH", "目录路径为空或包含非法字符", int(HTTPStatus.BAD_REQUEST))
        if re.match(r"^[A-Za-z]:", raw_path):
            raise SecurityBoundaryError(
                "LOCAL_PC_PATH_ON_NAS",
                "NAS 存储目录不接受 Windows 盘符路径",
                int(HTTPStatus.BAD_REQUEST),
            )
        if not raw_path.startswith("/"):
            raise SecurityBoundaryError("INVALID_PATH", "NAS 目录路径必须以 / 开头", int(HTTPStatus.BAD_REQUEST))

        raw_parts = [seg for seg in raw_path.split("/") if seg != ""]
        if any(seg in (".", "..") for seg in raw_parts):
            raise SecurityBoundaryError("PATH_TRAVERSAL_DENIED", "禁止包含路径穿越段 (..)")
        if any(not seg.strip() for seg in raw_parts):
            raise SecurityBoundaryError("INVALID_PATH", "目录路径禁止包含纯空白目录段", int(HTTPStatus.BAD_REQUEST))
        if any(seg in RESERVED_INTERNAL_DIR_NAMES for seg in raw_parts):
            raise SecurityBoundaryError(
                "RESERVED_INTERNAL_DIR_DENIED",
                "禁止访问受保护的插件内部暂存目录",
                int(HTTPStatus.FORBIDDEN),
            )

        canonical_input = "/" + "/".join(raw_parts)
        lowered = canonical_input.lower()
        for sys_prefix in FORBIDDEN_SYSTEM_PREFIXES:
            if lowered == sys_prefix or lowered.startswith(sys_prefix + "/"):
                raise SecurityBoundaryError(
                    "SYSTEM_PARTITION_DENIED",
                    "禁止访问或挂载宿主机系统分区与受管程序目录",
                )

        data_prefixes = (
            f"/nas/pool0/{self.owner_id}/data",
            f"/nas/pool0/{self.uid_num}/data",
        )
        bak_prefixes = (
            f"/nas/pool0/{self.owner_id}/bak",
            f"/nas/pool0/{self.uid_num}/bak",
        )
        owner_prefixes = (
            f"/nas/pool0/{self.owner_id}",
            f"/nas/pool0/{self.uid_num}",
        )
        rel_subpath: PurePosixPath | None = None
        for prefix in data_prefixes:
            if canonical_input == prefix:
                rel_subpath = PurePosixPath(".")
                break
            if canonical_input.startswith(prefix + "/"):
                rel_subpath = PurePosixPath(canonical_input[len(prefix) + 1 :])
                break

        if rel_subpath is None:
            if canonical_input == "/data" or canonical_input.startswith("/data/"):
                raise SecurityBoundaryError(
                    "SYSTEM_PARTITION_DENIED",
                    "禁止将业务目录指向宿主机 /data 分区",
                )
            for bak_prefix in bak_prefixes:
                if canonical_input == bak_prefix or canonical_input.startswith(bak_prefix + "/"):
                    raise SecurityBoundaryError(
                        "FIRMWARE_BACKUP_DIR_DENIED",
                        f"禁止将插件业务目录指向固件动态备份目录 /nas/pool0/{self.owner_id}/bak",
                    )
            for owner_prefix in owner_prefixes:
                if canonical_input == owner_prefix or canonical_input.startswith(owner_prefix + "/"):
                    raise SecurityBoundaryError(
                        "OUTSIDE_DATA_POOL",
                        f"业务目录必须位于机主常规数据目录 {self.default_logical_root} 内",
                    )
            if canonical_input == "/nas/pool0" or canonical_input.startswith("/nas/pool0/"):
                raise SecurityBoundaryError(
                    "CROSS_OWNER_POOL_DENIED",
                    "禁止跨出当前机主的数据池目录",
                )
            raise SecurityBoundaryError(
                "OUTSIDE_DATA_POOL",
                f"业务目录必须位于机主常规数据目录 {self.default_logical_root} 内",
            )

        if os.name == "nt" and str(rel_subpath) != ".":
            for seg in rel_subpath.parts:
                dot_idx = seg.find(".")
                raw_stem = seg if dot_idx == -1 else seg[:dot_idx]
                if (
                    raw_stem.rstrip().upper() in WINDOWS_RESERVED_DEVICE_NAMES
                    or WINDOWS_FORBIDDEN_NAME_CHARS_RE.search(seg)
                ):
                    validate_subfolder_name(seg)

        candidate = self.data_root if str(rel_subpath) == "." else (self.data_root / Path(rel_subpath.as_posix()))
        # Walk existing path components without following symlinks outside data_root
        try:
            self._verify_no_symlink_escape(candidate)
            resolved = candidate.resolve()
        except OSError as exc:
            if exc.errno != errno.ENAMETOOLONG:
                raise
            raise SecurityBoundaryError("INVALID_PATH", "目录路径过长，请缩短目录名后重试。", 400) from exc
        try:
            rel_resolved = resolved.relative_to(self.data_root)
        except ValueError as exc:
            raise SecurityBoundaryError(
                "SYMLINK_ESCAPE_DENIED",
                "检测到目录符号链接越界逃逸出机主数据目录",
            ) from exc

        rel_posix = rel_resolved.as_posix()
        if rel_posix == ".":
            logical = self.default_logical_root
        else:
            logical = f"{self.default_logical_root}/{rel_posix}"
        return logical, resolved

    def _verify_no_symlink_escape(self, target: Path) -> None:
        try:
            raw_mount_lst = os.lstat(self._raw_pool_mount)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(raw_mount_lst.st_mode) or not stat.S_ISDIR(raw_mount_lst.st_mode):
            raise SecurityBoundaryError(
                "SYMLINK_ESCAPE_DENIED",
                "数据池挂载点不允许为符号链接或非常规目录",
            )
        try:
            rel = target.relative_to(self.pool_mount)
        except ValueError as exc:
            raise SecurityBoundaryError("OUTSIDE_DATA_POOL", "目录越出机主数据池") from exc
        curr = self.pool_mount
        parts = rel.parts
        for idx, part in enumerate(parts):
            curr = curr / part
            try:
                lst = os.lstat(curr)
            except FileNotFoundError:
                break
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError(
                    "SYMLINK_ESCAPE_DENIED",
                    "机主业务数据目录不允许通过符号链接跳转",
                )
            if (idx < len(parts) - 1 or curr in (self.owner_root, self.data_root)) and not stat.S_ISDIR(lst.st_mode):
                raise SecurityBoundaryError(
                    "SYMLINK_ESCAPE_DENIED",
                    "机主业务数据目录组件必须为常规目录",
                )

    def list_directories(self, parent_logical: str | None = None, *, max_entries: int = 500) -> list[str]:
        """List non-hidden subdirectories without mutating disk state or allocating unbounded entries."""
        target_logical = (
            self.default_logical_root
            if (parent_logical is None or parent_logical == "")
            else parent_logical
        )
        if (self.require_ready or self.require_mount) and not self.is_pool_ready():
            return []
        norm_parent, parent_host = self.normalize_logical_and_host_path(target_logical)
        try:
            parent_lst = os.lstat(parent_host)
        except OSError:
            return []
        if stat.S_ISLNK(parent_lst.st_mode) or not stat.S_ISDIR(parent_lst.st_mode):
            return []
        bounded_limit = max(1, min(2000, int(max_entries)))
        # Allow ordinary folders containing thousands of non-directory files,
        # but keep the scan itself bounded on low-resource NAS hardware.
        max_scan_entries = max(32768, bounded_limit * 32)
        discovered: set[str] = {norm_parent}
        child_names: list[str] = []
        try:
            with os.scandir(parent_host) as it:
                for idx, entry in enumerate(it):
                    if idx >= max_scan_entries:
                        if parent_logical:
                            raise SecurityBoundaryError(
                                "DIRECTORY_SCAN_LIMIT", "目录包含过多文件，无法完整列出子目录，请直接输入目标路径。",
                                int(HTTPStatus.CONFLICT),
                            )
                        break
                    if len(child_names) >= bounded_limit:
                        break
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    child_names.append(entry.name)
        except OSError:
            return []
        child_names.sort()
        for name in child_names[:bounded_limit]:
            child = parent_host / name
            try:
                lst = os.lstat(child)
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                    continue
                resolved_child = child.resolve(strict=True)
                rel = resolved_child.relative_to(self.data_root).as_posix()
                lst_after = os.lstat(child)
                if stat.S_ISLNK(lst_after.st_mode) or not stat.S_ISDIR(lst_after.st_mode):
                    continue
            except (OSError, ValueError):
                continue
            discovered.add(f"{self.default_logical_root}/{rel}")
        return sorted(discovered)

    def create_subdirectory(self, parent_logical: str, name: str) -> str:
        validate_subfolder_name(name)
        norm_parent, host_parent = self.normalize_logical_and_host_path(parent_logical)
        self._assert_no_case_insensitive_conflict(host_parent, name)
        combined = f"{norm_parent}/{name}"
        if self.require_ready or self.require_mount:
            norm_target, _ = self.ensure_host_dir(combined, validate_new_segments=True)
            return norm_target
        try:
            raw_lst = os.lstat(self._raw_pool_mount)
        except FileNotFoundError:
            missing_parents: list[Path] = []
            anc = self._raw_pool_mount
            while True:
                try:
                    anc_lst = os.lstat(anc)
                except FileNotFoundError:
                    missing_parents.append(anc)
                    if anc.parent == anc:
                        break
                    anc = anc.parent
                    continue
                if stat.S_ISLNK(anc_lst.st_mode) or not stat.S_ISDIR(anc_lst.st_mode):
                    raise SecurityBoundaryError(
                        "SYMLINK_ESCAPE_DENIED",
                        "数据池挂载点上级路径不允许为符号链接或非常规目录",
                    )
                break
            for new_dir in reversed(missing_parents):
                created_here = False
                try:
                    new_dir.mkdir(mode=0o755)
                    created_here = True
                except FileExistsError:
                    pass
                created_lst = os.lstat(new_dir)
                if stat.S_ISLNK(created_lst.st_mode) or not stat.S_ISDIR(created_lst.st_mode):
                    raise SecurityBoundaryError(
                        "SYMLINK_ESCAPE_DENIED",
                        "数据池挂载点路径不允许为符号链接或非常规目录",
                    )
                if created_here:
                    try:
                        os.chmod(new_dir, 0o755)
                    except OSError:
                        pass
            self.pool_mount = self._raw_pool_mount.resolve()
            self.owner_root = self.pool_mount / self.owner_id
            self.data_root = self.owner_root / "data"
            self.backup_root = self.owner_root / "bak"
        else:
            if stat.S_ISLNK(raw_lst.st_mode) or not stat.S_ISDIR(raw_lst.st_mode):
                raise SecurityBoundaryError(
                    "SYMLINK_ESCAPE_DENIED",
                    "数据池挂载点不允许为符号链接或非常规目录",
                )
        norm_target, host_target = self.normalize_logical_and_host_path(combined)
        self._verify_no_symlink_escape(host_target)
        self._mkdir_segments_below_pool(
            host_target,
            validate_new_segments=True,
            requested_data_parts=self._extract_requested_data_parts(combined),
        )
        return norm_target
