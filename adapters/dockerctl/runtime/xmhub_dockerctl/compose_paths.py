"""Compose host-path, volume mount, tmpfs, and environment security auditing."""

from __future__ import annotations

from collections.abc import Collection
from .compose_parser import _escape_compose_dollars

import os
import posixpath
import re
from http import HTTPStatus
from pathlib import Path
from typing import Any

from hub.security import DataPoolSandbox, SecurityBoundaryError

from .cli_errors import (
    ENV_VAR_NAME_RE,
    HOST_AFFECTING_BIND_MODES,
    NAMED_VOLUME_RE,
    _PROTECTED_BACKUP_LOGICAL_RE,
)
from .compose_parser import (
    _parse_strict_yaml_bool,
    _unescape_compose_dollars,
)

ALLOWED_HOST_PRIVILEGE_BIND_MODES = frozenset(
    {
        "ro",
        "rw",
        "z",
        "Z",
        "rprivate",
        "private",
        "rshared",
        "shared",
        "rslave",
        "slave",
        "cached",
        "delegated",
        "consistent",
        "nocopy",
    }
)


def _audit_service_tmpfs_entry(raw_entry: Any, *, svc_name: str) -> str:
    if not isinstance(raw_entry, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw_entry):
        raise SecurityBoundaryError(
            "INVALID_VOLUME_SPEC",
            f"服务 {svc_name} 的 tmpfs 路径必须为合法字符串且不含控制字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    trimmed = raw_entry.strip()
    if not trimmed:
        raise SecurityBoundaryError(
            "INVALID_VOLUME_SPEC",
            f"服务 {svc_name} 的 tmpfs 挂载路径不能为空",
            int(HTTPStatus.BAD_REQUEST),
        )
    if ":" in trimmed:
        target_part, opts_part = trimmed.split(":", 1)
        if ":" in opts_part:
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                f"服务 {svc_name} 的 tmpfs 格式无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        opts = [o.strip() for o in opts_part.split(",") if o.strip()]
        if not opts:
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                f"服务 {svc_name} 的 tmpfs 挂载选项不能为空",
                int(HTTPStatus.BAD_REQUEST),
            )
        for opt in opts:
            low_opt = opt.lower()
            if low_opt in ("suid", "dev"):
                raise SecurityBoundaryError(
                    "SECURITY_OPT_DOWNGRADE_DENIED",
                    f"安全基线禁止在 tmpfs 中启用 {opt} 权限选项",
                )
            if not re.fullmatch(
                r"(?:ro|rw|nosuid|nodev|noexec|exec|async|sync|size=[0-9]+[kKmMgG]?|mode=0?[0-7]{3,4})",
                low_opt,
            ):
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    f"服务 {svc_name} 的 tmpfs 包含不允许的选项: {opt}",
                    int(HTTPStatus.BAD_REQUEST),
                )
    else:
        target_part = trimmed
    unescaped_target = _unescape_compose_dollars(target_part)
    if not unescaped_target.startswith("/") or "/../" in f"{unescaped_target}/" or unescaped_target.endswith("/.."):
        raise SecurityBoundaryError(
            "INVALID_VOLUME_SPEC",
            f"服务 {svc_name} 的 tmpfs 容器目标路径必须为绝对路径",
            int(HTTPStatus.BAD_REQUEST),
        )
    return trimmed


_FINDING_CATEGORY_META: dict[str, tuple[str, str]] = {
    "privileged": (
        "特权模式 (privileged)",
        "容器将获得宿主机内核几乎全部特权，客观上等效于宿主机 root。",
    ),
    "host_namespace": (
        "宿主机命名空间共享",
        "容器直接共享宿主机网络、进程 (PID)、IPC、UTS 或用户命名空间，可能观测或操控宿主机进程与端口。",
    ),
    "host_devices": (
        "宿主机设备直通 (devices)",
        "将宿主机硬件或内核设备节点直接映射进容器。",
    ),
    "kernel_capabilities_and_security": (
        "内核能力与安全策略放宽",
        "授予非常规 Linux Capabilities、放宽 seccomp/AppArmor/no-new-privileges，或调整 sysctls/附加组。",
    ),
    "host_bind_mounts": (
        "宿主机路径与挂载选项",
        "数据池外的路径必须事先存在。挂载传播或 SELinux 重标记也可能影响宿主机上的挂载与文件访问。",
    ),
    "external_resources": (
        "外部非受管资源与扩展网络",
        "引用外部已有卷/网络、全局名称、macvlan/host 网络驱动或继承其他容器挂载卷。",
    ),
}


class _HostPrivilegeFindingsCollector:
    """Group host-privileged capabilities by impact category without duplicate YAML-key spam."""

    def __init__(self) -> None:
        self._buckets: dict[str, dict[str, Any]] = {}

    def add(self, category: str, item: str, *, high_risk: bool = False) -> None:
        title, summary = _FINDING_CATEGORY_META.get(category, (category, category))
        bucket = self._buckets.get(category)
        if bucket is None:
            bucket = {
                "category": category,
                "title": title,
                "summary": summary,
                "items": [],
                "highRisk": False,
                "_seen": set(),
            }
            self._buckets[category] = bucket
        if high_risk:
            bucket["highRisk"] = True
        if item not in bucket["_seen"]:
            bucket["_seen"].add(item)
            bucket["items"].append(item)

    def to_list(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for cat in _FINDING_CATEGORY_META:
            bucket = self._buckets.get(cat)
            if bucket is not None:
                out.append(
                    {
                        "category": bucket["category"],
                        "title": bucket["title"],
                        "summary": bucket["summary"],
                        "items": list(bucket["items"]),
                        "highRisk": bool(bucket["highRisk"]),
                    }
                )
        for cat, bucket in self._buckets.items():
            if cat not in _FINDING_CATEGORY_META:
                out.append(
                    {
                        "category": bucket["category"],
                        "title": bucket["title"],
                        "summary": bucket["summary"],
                        "items": list(bucket["items"]),
                        "highRisk": bool(bucket["highRisk"]),
                    }
                )
        return out


def _is_protected_posix_path(norm_posix: str) -> bool:
    cleaned = posixpath.normpath("/" + norm_posix.lstrip("/")) if norm_posix.startswith("/") else norm_posix
    if cleaned == "/data/docker" or cleaned.startswith("/data/docker/"):
        return True
    return bool(_PROTECTED_BACKUP_LOGICAL_RE.fullmatch(cleaned))


def _resolved_posix_path(resolved: Path) -> str:
    res_posix = resolved.as_posix()
    if os.name == "nt":
        res_posix = re.sub(r"^[A-Za-z]:", "", res_posix)
        if not res_posix.startswith("/"):
            res_posix = "/" + res_posix.lstrip("/")
    return posixpath.normpath(res_posix)


def _assert_not_protected_host_path(
    raw_path: str,
    sandbox: DataPoolSandbox,
    *,
    allow_host_privilege: bool = True,
    resolved_paths: set[str] | None = None,
) -> str:
    """Enforce the permanent hard red line blocking `/data/docker` and `/nas/pool0/*/bak` in all modes."""
    invalid_code = "INVALID_VOLUME_SPEC" if allow_host_privilege else "SYSTEM_MOUNT_DENIED"
    invalid_status = int(HTTPStatus.BAD_REQUEST) if allow_host_privilege else int(HTTPStatus.FORBIDDEN)
    if (
        not isinstance(raw_path, str)
        or not raw_path.strip()
        or "\x00" in raw_path
        or "\\" in raw_path
        or any(ord(c) < 32 or ord(c) == 127 for c in raw_path)
    ):
        raise SecurityBoundaryError(invalid_code, "宿主机挂载路径格式非法或包含控制字符", invalid_status)
    if re.match(r"^[A-Za-z]:", raw_path) or not raw_path.startswith("/"):
        raise SecurityBoundaryError(invalid_code, "宿主机挂载路径必须为有效的 POSIX 绝对路径", invalid_status)

    raw_parts = [seg for seg in raw_path.split("/") if seg != ""]
    norm = posixpath.normpath("/" + "/".join(raw_parts))
    if _is_protected_posix_path(norm):
        raise SecurityBoundaryError(
            "PROTECTED_HOST_PATH_DENIED",
            f"永久安全红线禁止直接挂载固件受保护路径（/data/docker 或 /nas/pool0/*/bak）: {norm}",
            int(HTTPStatus.FORBIDDEN),
        )

    cand_paths: list[Path] = [Path(norm)]
    if norm == "/nas/pool0" or norm.startswith("/nas/pool0/"):
        rest = norm[len("/nas/pool0") :].lstrip("/")
        cand_paths.append(sandbox._raw_pool_mount / rest if rest else sandbox._raw_pool_mount)
        cand_paths.append(sandbox.pool_mount / rest if rest else sandbox.pool_mount)
        uid_prefix = f"{sandbox.uid_num}/"
        if rest == sandbox.uid_num or rest.startswith(uid_prefix):
            owner_rest = rest[len(sandbox.uid_num) :].lstrip("/")
            owner_sub = f"{sandbox.owner_id}/{owner_rest}" if owner_rest else sandbox.owner_id
            cand_paths.append(sandbox._raw_pool_mount / owner_sub)
            cand_paths.append(sandbox.pool_mount / owner_sub)

    pool_roots: list[Path] = []
    for p_root in (sandbox._raw_pool_mount, sandbox.pool_mount):
        try:
            pool_roots.append(p_root.resolve(strict=False))
        except OSError:
            pool_roots.append(p_root)

    for cand in cand_paths:
        try:
            resolved = cand.resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise SecurityBoundaryError(invalid_code, "无法核实宿主机挂载路径", invalid_status) from exc
        for p_root in pool_roots:
            try:
                rel = resolved.relative_to(p_root)
                if resolved_paths is not None:
                    resolved_paths.add(posixpath.normpath("/nas/pool0/" + rel.as_posix()))
                if len(rel.parts) >= 2 and rel.parts[1] == "bak":
                    raise SecurityBoundaryError(
                        "PROTECTED_HOST_PATH_DENIED",
                        f"永久安全红线禁止通过路径别名或符号链接挂载固件备份目录 (/nas/pool0/*/bak): {norm}",
                        int(HTTPStatus.FORBIDDEN),
                    )
            except ValueError:
                pass
        res_posix = _resolved_posix_path(resolved)
        if resolved_paths is not None:
            resolved_paths.add(res_posix)
        if _is_protected_posix_path(res_posix):
            raise SecurityBoundaryError(
                "PROTECTED_HOST_PATH_DENIED",
                f"永久安全红线禁止通过路径别名或符号链接挂载受保护目录 ({res_posix}): {norm}",
                int(HTTPStatus.FORBIDDEN),
            )
    return norm


def _is_high_risk_host_mount(
    norm_path: str,
    *,
    mode_tokens: Collection[str] = (),
    owner_id: str = "",
) -> bool:
    if HOST_AFFECTING_BIND_MODES.intersection(mode_tokens):
        return True
    low = norm_path.lower()
    if low in (
        "/",
        "/var",
        "/var/run",
        "/run",
        "/var/run/docker.sock",
        "/run/docker.sock",
        "/etc",
        "/data",
        "/data/plugin",
        "/root",
        "/proc",
        "/sys",
        "/dev",
        "/boot",
        "/usr",
        "/lib",
        "/lib64",
        "/bin",
        "/sbin",
        "/nas",
        "/nas/pool0",
    ):
        return True
    if owner_id and low in (f"/nas/pool0/{owner_id.lower()}", f"/nas/pool0/{owner_id.lstrip('u').lower()}"):
        return True
    if re.fullmatch(r"/nas/pool0/[^/]+", low):
        return True
    return any(
        low.startswith(prefix)
        for prefix in (
            "/var/run/docker.sock",
            "/run/docker.sock",
            "/etc/",
            "/data/plugin/",
            "/proc/",
            "/sys/",
            "/dev/",
        )
    )


def _protected_parent_exposure_note(norm_path: str) -> str:
    low = norm_path.lower()
    if low == "/":
        return "（注意：该父级目录包含受保护路径 /data/docker 与 /nas/pool0/*/bak）"
    if low == "/data":
        return "（注意：该父级目录包含受保护路径 /data/docker）"
    if low in ("/nas", "/nas/pool0") or re.fullmatch(r"/nas/pool0/[^/]+", low):
        return "（注意：该父级目录包含受保护路径 /nas/pool0/*/bak）"
    return ""


def _assert_no_control_chars(node: Any, *, field_name: str) -> None:
    if isinstance(node, str):
        if "\x00" in node or any(ord(c) < 32 and c not in ("\t", "\n", "\r") or ord(c) == 127 for c in node):
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_YAML",
                f"Compose 字段 {field_name} 包含非法控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        return
    if isinstance(node, list):
        for idx, item in enumerate(node):
            _assert_no_control_chars(item, field_name=f"{field_name}[{idx}]")
        return
    if isinstance(node, dict):
        for k, v in node.items():
            if not isinstance(k, str):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"Compose 字段 {field_name} 映射键必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            _assert_no_control_chars(k, field_name=f"{field_name}.<key>")
            _assert_no_control_chars(v, field_name=f"{field_name}.{k}")


def _parse_short_bind_mode_tokens(
    mode_tokens: list[str],
) -> tuple[bool | None, dict[str, Any], str | None]:
    read_only_opt: bool | None = None
    bind_opt: dict[str, Any] = {"create_host_path": False}
    consistency_opt: str | None = None
    for tok in mode_tokens:
        if tok == "nocopy":
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "宿主机绑定挂载不支持 nocopy 选项（仅适用于命名卷）",
                int(HTTPStatus.BAD_REQUEST),
            )
        if tok in ("ro", "rw"):
            val = tok == "ro"
            if read_only_opt is not None and read_only_opt != val:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "卷挂载模式不能同时指定 ro 与 rw",
                    int(HTTPStatus.BAD_REQUEST),
                )
            read_only_opt = val
            continue
        if tok in ("rprivate", "private", "rshared", "shared", "rslave", "slave"):
            prev_prop = bind_opt.get("propagation")
            if prev_prop is not None and prev_prop != tok:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "卷挂载模式不能同时指定多个冲突的 propagation 选项",
                    int(HTTPStatus.BAD_REQUEST),
                )
            bind_opt["propagation"] = tok
            continue
        if tok in ("z", "Z"):
            prev_sel = bind_opt.get("selinux")
            if prev_sel is not None and prev_sel != tok:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "卷挂载模式不能同时指定 z 与 Z SELinux 选项",
                    int(HTTPStatus.BAD_REQUEST),
                )
            bind_opt["selinux"] = tok
            continue
        if tok in ("cached", "delegated", "consistent"):
            if consistency_opt is not None and consistency_opt != tok:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "卷挂载模式不能同时指定多个冲突的 consistency 选项",
                    int(HTTPStatus.BAD_REQUEST),
                )
            consistency_opt = tok
    return read_only_opt, bind_opt, consistency_opt


def _audit_and_rewrite_service_volume(
    vol_entry: Any,
    declared_named_volumes: set[str],
    sandbox: DataPoolSandbox,
    pending_host_dirs: list[str],
    *,
    svc_name: str = "service",
    allow_host_privilege: bool = False,
    findings: _HostPrivilegeFindingsCollector | None = None,
) -> str | dict[str, Any]:
    if isinstance(vol_entry, str):
        if any(ord(c) < 32 or ord(c) == 127 for c in vol_entry):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "卷挂载配置包含非法控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        raw_spec = vol_entry
        if ":" not in raw_spec:
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "卷挂载必须明确指定宿主机源路径（或已声明命名卷）与容器目标路径",
                int(HTTPStatus.BAD_REQUEST),
            )
        # Reject Windows drive-letter style or malformed multi-colon specs
        parts = raw_spec.split(":")
        if len(parts) not in (2, 3):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "短语法卷挂载仅支持 source:target[:ro|rw]",
                int(HTTPStatus.BAD_REQUEST),
            )
        src_spec = parts[0]
        dst_spec = parts[1]
        raw_mode_spec = parts[2].strip() if len(parts) == 3 else ""
        if not dst_spec.startswith("/"):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "容器内挂载目标路径必须以 / 开头",
                int(HTTPStatus.BAD_REQUEST),
            )
        mode_tokens: list[str] = []
        if raw_mode_spec:
            mode_tokens = [tok.strip() for tok in raw_mode_spec.split(",") if tok.strip()]
            if allow_host_privilege:
                if not mode_tokens or any(tok not in ALLOWED_HOST_PRIVILEGE_BIND_MODES for tok in mode_tokens):
                    raise SecurityBoundaryError(
                        "INVALID_VOLUME_SPEC",
                        f"卷挂载模式参数无效: {raw_mode_spec}",
                        int(HTTPStatus.BAD_REQUEST),
                    )
            else:
                if raw_mode_spec not in ("ro", "rw"):
                    raise SecurityBoundaryError(
                        "INVALID_VOLUME_SPEC",
                        "卷挂载读写模式仅允许 ro 或 rw",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                mode_tokens = [raw_mode_spec]
        mode_suffix = f":{','.join(mode_tokens)}" if mode_tokens else ""

        if NAMED_VOLUME_RE.fullmatch(src_spec) and src_spec in declared_named_volumes:
            return f"{src_spec}:{dst_spec}{mode_suffix}"

        if "nocopy" in mode_tokens:
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "宿主机绑定挂载不支持 nocopy 选项（仅适用于命名卷）",
                int(HTTPStatus.BAD_REQUEST),
            )

        unescaped_src = _unescape_compose_dollars(src_spec)
        try:
            norm_logical, host_resolved = sandbox.normalize_logical_and_host_path(unescaped_src)
        except SecurityBoundaryError as exc:
            resolved_paths: set[str] = set()
            norm_host = _assert_not_protected_host_path(
                unescaped_src,
                sandbox,
                allow_host_privilege=allow_host_privilege,
                resolved_paths=resolved_paths,
            )
            if not allow_host_privilege:
                raise SecurityBoundaryError(
                    "SYSTEM_MOUNT_DENIED",
                    f"禁止挂载机主外挂数据池之外的宿主机路径: {exc.message}",
                ) from exc
            read_only_opt, bind_opt, consistency_opt = _parse_short_bind_mode_tokens(mode_tokens)
            out_host_bind: dict[str, Any] = {
                "type": "bind",
                "source": _escape_compose_dollars(norm_host),
                "target": dst_spec,
                "bind": bind_opt,
            }
            if read_only_opt is not None:
                out_host_bind["read_only"] = read_only_opt
            if consistency_opt is not None:
                out_host_bind["consistency"] = consistency_opt
            if findings is not None:
                note = next((note for p in sorted(resolved_paths | {norm_host}) if (note := _protected_parent_exposure_note(p))), "")
                findings.add(
                    "host_bind_mounts",
                    f"{svc_name}: {norm_host} -> {dst_spec}{mode_suffix}{note}",
                    high_risk=any(_is_high_risk_host_mount(
                        path,
                        mode_tokens=mode_tokens,
                        owner_id=sandbox.owner_id,
                    ) for path in resolved_paths | {norm_host}),
                )
            return out_host_bind

        if not host_resolved.is_file():
            pending_host_dirs.append(norm_logical)
        if findings is not None and HOST_AFFECTING_BIND_MODES.intersection(mode_tokens):
            findings.add("host_bind_mounts", f"{svc_name}: {norm_logical} -> {dst_spec}{mode_suffix}", high_risk=True)
        read_only_opt, bind_opt, consistency_opt = _parse_short_bind_mode_tokens(mode_tokens)
        result = {"type": "bind", "source": _escape_compose_dollars(host_resolved.as_posix()),
                  "target": dst_spec, "bind": bind_opt}
        if read_only_opt is not None:
            result["read_only"] = read_only_opt
        if consistency_opt is not None:
            result["consistency"] = consistency_opt
        return result

    if isinstance(vol_entry, dict):
        allowed_vol_keys = (
            {"type", "source", "target", "read_only", "bind", "volume", "consistency"}
            if allow_host_privilege
            else {"type", "source", "target", "read_only"}
        )
        extra_v = set(vol_entry.keys()) - allowed_vol_keys
        if extra_v:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_FIELD",
                f"卷定义包含未授权属性: {', '.join(sorted(extra_v))}",
                int(HTTPStatus.BAD_REQUEST),
            )
        v_type = str(vol_entry.get("type") or "bind").strip().lower()
        raw_target = vol_entry.get("target")
        if not isinstance(raw_target, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw_target):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "容器内挂载 target 必须为合法字符串且不含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        target = raw_target
        if not target.startswith("/"):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "容器内挂载 target 必须以 / 开头",
                int(HTTPStatus.BAD_REQUEST),
            )
        consistency_val: str | None = None
        if allow_host_privilege and "consistency" in vol_entry and vol_entry["consistency"] is not None:
            raw_cons = vol_entry["consistency"]
            if not isinstance(raw_cons, str) or raw_cons.strip().lower() not in (
                "consistent",
                "cached",
                "delegated",
            ):
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "volumes[].consistency 仅支持 consistent、cached 或 delegated",
                    int(HTTPStatus.BAD_REQUEST),
                )
            consistency_val = raw_cons.strip().lower()
        if v_type == "tmpfs":
            if "source" in vol_entry and vol_entry["source"] not in (None, ""):
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "tmpfs 挂载不允许指定宿主机 source",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if consistency_val is not None:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "tmpfs 挂载不支持 consistency 属性",
                    int(HTTPStatus.BAD_REQUEST),
                )
            out_tmpfs: dict[str, Any] = {"type": "tmpfs", "target": target}
            if "read_only" in vol_entry:
                out_tmpfs["read_only"] = _parse_strict_yaml_bool(
                    vol_entry["read_only"],
                    field_name="volumes[].read_only",
                )
            return out_tmpfs
        raw_src = vol_entry.get("source")
        src_raw = "" if raw_src is None else raw_src
        if not isinstance(src_raw, str) or any(ord(c) < 32 or ord(c) == 127 for c in src_raw):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "卷挂载 source 必须为合法字符串且不含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        if v_type == "volume" and NAMED_VOLUME_RE.fullmatch(src_raw) and src_raw in declared_named_volumes:
            out_v: dict[str, Any] = {"type": "volume", "source": src_raw, "target": target}
            if "read_only" in vol_entry:
                out_v["read_only"] = _parse_strict_yaml_bool(
                    vol_entry["read_only"],
                    field_name="volumes[].read_only",
                )
            if consistency_val is not None:
                out_v["consistency"] = consistency_val
            if allow_host_privilege and isinstance(vol_entry.get("volume"), dict):
                _assert_no_control_chars(vol_entry["volume"], field_name="volumes[].volume")
                out_v["volume"] = dict(vol_entry["volume"])
            return out_v
        if v_type not in ("bind", "volume"):
            raise SecurityBoundaryError("SYSTEM_MOUNT_DENIED", f"禁止使用挂载类型 {v_type}")

        bind_tokens: list[str] = []
        clean_bind_opt: dict[str, Any] | None = None
        if allow_host_privilege and "bind" in vol_entry and vol_entry["bind"] is not None:
            raw_bind_opt = vol_entry["bind"]
            if not isinstance(raw_bind_opt, dict):
                raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "volumes[].bind 必须为对象", int(HTTPStatus.BAD_REQUEST))
            bad_bk = set(raw_bind_opt.keys()) - {"propagation", "selinux", "create_host_path"}
            if bad_bk:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    f"volumes[].bind 包含不支持字段: {', '.join(sorted(bad_bk))}",
                    int(HTTPStatus.BAD_REQUEST),
                )
            clean_bind_opt = {}
            if "propagation" in raw_bind_opt and raw_bind_opt["propagation"] is not None:
                prop = str(raw_bind_opt["propagation"]).strip().lower()
                if prop not in ("rprivate", "private", "rshared", "shared", "rslave", "slave"):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "volumes[].bind.propagation 非法", int(HTTPStatus.BAD_REQUEST))
                clean_bind_opt["propagation"] = prop
                bind_tokens.append(prop)
            if "selinux" in raw_bind_opt and raw_bind_opt["selinux"] is not None:
                raw_sel = raw_bind_opt["selinux"]
                if not isinstance(raw_sel, str) or raw_sel.strip() not in ("z", "Z"):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "volumes[].bind.selinux 仅允许 z 或 Z", int(HTTPStatus.BAD_REQUEST))
                clean_bind_opt["selinux"] = raw_sel.strip()
                bind_tokens.append(raw_sel.strip())
            if "create_host_path" in raw_bind_opt:
                clean_bind_opt["create_host_path"] = _parse_strict_yaml_bool(
                    raw_bind_opt["create_host_path"],
                    field_name="volumes[].bind.create_host_path",
                )

        unescaped_src = _unescape_compose_dollars(src_raw)
        try:
            norm_logical, host_resolved = sandbox.normalize_logical_and_host_path(unescaped_src)
        except SecurityBoundaryError as exc:
            resolved_paths: set[str] = set()
            norm_host = _assert_not_protected_host_path(
                unescaped_src,
                sandbox,
                allow_host_privilege=allow_host_privilege,
                resolved_paths=resolved_paths,
            )
            if not allow_host_privilege:
                raise SecurityBoundaryError(
                    "SYSTEM_MOUNT_DENIED",
                    f"禁止挂载机主外挂数据池之外的宿主机路径: {exc.message}",
                ) from exc
            if clean_bind_opt is not None and clean_bind_opt.get("create_host_path") is True:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "数据池之外的宿主机挂载禁止启用 bind.create_host_path=true，请先在宿主机手动准备目标路径",
                    int(HTTPStatus.BAD_REQUEST),
                )
            bind_out = dict(clean_bind_opt) if clean_bind_opt is not None else {}
            bind_out["create_host_path"] = False
            out_host_bind: dict[str, Any] = {
                "type": "bind",
                "source": _escape_compose_dollars(norm_host),
                "target": target,
                "bind": bind_out,
            }
            if "read_only" in vol_entry:
                out_host_bind["read_only"] = _parse_strict_yaml_bool(
                    vol_entry["read_only"],
                    field_name="volumes[].read_only",
                )
            if consistency_val is not None:
                out_host_bind["consistency"] = consistency_val
            if findings is not None:
                options = (["ro"] if out_host_bind.get("read_only") else []) + bind_tokens
                mode_tag = ":" + ",".join(options) if options else ""
                note = next((note for p in sorted(resolved_paths | {norm_host}) if (note := _protected_parent_exposure_note(p))), "")
                findings.add(
                    "host_bind_mounts",
                    f"{svc_name}: {norm_host} -> {target}{mode_tag}{note}",
                    high_risk=any(_is_high_risk_host_mount(
                        path,
                        mode_tokens=bind_tokens,
                        owner_id=sandbox.owner_id,
                    ) for path in resolved_paths | {norm_host}),
                )
            return out_host_bind

        if (clean_bind_opt is None or clean_bind_opt.get("create_host_path") is not False) and not host_resolved.is_file():
            pending_host_dirs.append(norm_logical)
        if findings is not None and HOST_AFFECTING_BIND_MODES.intersection(bind_tokens):
            findings.add("host_bind_mounts", f"{svc_name}: {norm_logical} -> {target}:{','.join(bind_tokens)}", high_risk=True)
        out_bind: dict[str, Any] = {
            "type": "bind",
            "source": _escape_compose_dollars(host_resolved.as_posix()),
            "target": target,
        }
        if "read_only" in vol_entry:
            out_bind["read_only"] = _parse_strict_yaml_bool(
                vol_entry["read_only"],
                field_name="volumes[].read_only",
            )
        out_bind["bind"] = {**(clean_bind_opt or {}), "create_host_path": False}
        if consistency_val is not None:
            out_bind["consistency"] = consistency_val
        return out_bind

    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "volumes 条目必须为字符串或映射对象", int(HTTPStatus.BAD_REQUEST))


def _audit_service_environment(
    raw_env: Any,
    *,
    svc_name: str,
) -> list[str] | dict[str, str | int | float | bool] | None:
    """Validate services.<svc>.environment and block valueless/null host-env inheritance."""
    if raw_env is None:
        return None
    if isinstance(raw_env, list):
        clean_list: list[str] = []
        for idx, item in enumerate(raw_env):
            if not isinstance(item, str):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment[{idx}] 必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if "=" not in item:
                raise SecurityBoundaryError(
                    "COMPOSE_INTERPOLATION_DENIED",
                    f"安全基线禁止在服务 {svc_name} 的 environment 中省略等号与字面量值 ({item!r})，防止从宿主机进程环境继承变量",
                )
            key, val = item.split("=", 1)
            if not ENV_VAR_NAME_RE.fullmatch(key):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment 变量名非法: {key!r}",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if "\x00" in val:
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment 变量 {key!r} 包含非法空字节",
                    int(HTTPStatus.BAD_REQUEST),
                )
            clean_list.append(f"{key}={val}")
        return clean_list
    if isinstance(raw_env, dict):
        clean_map: dict[str, str | int | float | bool] = {}
        for key, val in raw_env.items():
            if not isinstance(key, str) or not ENV_VAR_NAME_RE.fullmatch(key):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment 变量名非法: {key!r}",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if val is None:
                raise SecurityBoundaryError(
                    "COMPOSE_INTERPOLATION_DENIED",
                    f"安全基线禁止在服务 {svc_name} 的 environment 中将变量 {key!r} 设为 null 继承宿主机环境；如需空值请显式使用空字符串",
                )
            if not isinstance(val, (str, int, float, bool)):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment 变量 {key!r} 必须为标量字面量",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if isinstance(val, str) and "\x00" in val:
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment 变量 {key!r} 包含非法空字节",
                    int(HTTPStatus.BAD_REQUEST),
                )
            clean_map[key] = val
        return clean_map
    raise SecurityBoundaryError(
        "INVALID_COMPOSE_YAML",
        f"服务 {svc_name} 的 environment 必须为键值映射或 KEY=VALUE 字符串列表",
        int(HTTPStatus.BAD_REQUEST),
    )
