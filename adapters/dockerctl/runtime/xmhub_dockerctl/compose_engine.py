"""Docker Compose engine detection, verification, installation, and removal."""

from __future__ import annotations

import copy
import hmac
import posixpath
from hub.operations import format_progress_bytes
from hub.security import atomic_write_private_json, ensure_private_dir, read_private_json
from .compose_installer import COMPOSE_DOWNLOAD_SOURCES, MAX_COMPOSE_DOWNLOAD_BYTES, SHA256_HEX_RE, TRUSTED_EXTERNAL_COMPOSE_DIRS

import os
import secrets
import stat
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hub.operations import OperationConflictError
from hub.security import SecurityBoundaryError

from .cli_errors import (
    HOST_PRIVILEGE_BOUNDARY_WARNING,
    HostPrivilegeConfirmationRequired,
)
from .compose_installer import (
    DEFAULT_COMPOSE_ARM64_SHA256,
    DEFAULT_COMPOSE_ARM64_URL,
    DEFAULT_COMPOSE_VERSION,
    TRUSTED_NATIVE_COMPOSE_PLUGIN_DIRS,
    _parse_compose_version_output,
    _sha256_regular_file,
    download_compose_binary_to_file,
    normalize_optional_sha256,
    select_compose_download_sources,
    validate_compose_download_url,
    verify_elf64_aarch64_binary,
)

if TYPE_CHECKING:
    from .backend import DockerCtlBackend


class DockerComposeEngineService:
    """Detect, verify, install, and uninstall Docker Compose engines."""

    def __init__(self, backend: DockerCtlBackend) -> None:
        self._backend = backend

    def _managed_compose_bin_path(self) -> Path:
        return self._backend.compose_bin_dir / "docker-compose"

    def _is_managed_compose_regular_file(self) -> bool:
        try:
            if self._backend.compose_bin_dir.is_symlink():
                return False
            managed_bin = self._managed_compose_bin_path()
            if managed_bin.is_symlink():
                return False
            return managed_bin.is_file()
        except OSError:
            return False

    def _load_compose_engine_meta(self) -> dict[str, Any] | None:
        try:
            raw = read_private_json(self._backend.compose_meta_file)
        except (OSError, SecurityBoundaryError):
            return None
        return raw if isinstance(raw, dict) else None

    def _default_find_trusted_native_compose_plugin(self) -> str | None:
        if not self._backend._trusted_host_compose_verifier(
            self._backend.docker_bin,
            TRUSTED_EXTERNAL_COMPOSE_DIRS,
            exclude_dir=self._backend.compose_bin_dir,
        ):
            return None
        for plugin_dir in TRUSTED_NATIVE_COMPOSE_PLUGIN_DIRS:
            candidate = posixpath.join(plugin_dir, "docker-compose")
            if self._backend._trusted_host_compose_verifier(
                candidate,
                TRUSTED_NATIVE_COMPOSE_PLUGIN_DIRS,
                exclude_dir=self._backend.compose_bin_dir,
            ):
                return candidate
        return None

    def _verify_managed_compose_binary(
        self,
        meta: dict[str, Any] | None = None,
    ) -> tuple[bool, str, str, str, bool]:
        """Verify on-disk managed binary integrity and classify trust tier without executing it."""
        try:
            if self._backend.compose_bin_dir.is_symlink():
                return False, "", "受管 Compose 目录为符号链接，已禁止探测与执行。", "untrusted", False
            managed_bin = self._managed_compose_bin_path()
            if managed_bin.is_symlink():
                return False, "", "受管 Compose 二进制为符号链接，已禁止探测与执行。", "untrusted", False
            dir_st = self._backend.compose_bin_dir.lstat()
            bin_st = managed_bin.lstat()
            if not stat.S_ISDIR(dir_st.st_mode) or not stat.S_ISREG(bin_st.st_mode):
                return False, "", "受管 Compose 目标不是常规可执行文件。", "untrusted", False
            if not os.access(managed_bin, os.X_OK):
                return False, "", "受管 Compose 二进制缺少可执行权限。", "untrusted", False
            if os.name == "posix":
                allowed_uids = {0, os.geteuid()}
                if dir_st.st_uid not in allowed_uids or (dir_st.st_mode & 0o022) != 0:
                    return False, "", "受管 Compose 目录属主或写权限不符合安全基线，已禁止执行。", "untrusted", False
                if (
                    bin_st.st_uid not in allowed_uids
                    or (bin_st.st_mode & 0o022) != 0
                    or (bin_st.st_mode & 0o6000) != 0
                    or (bin_st.st_mode & 0o111) == 0
                ):
                    return False, "", "受管 Compose 二进制属主或权限位异常，已禁止执行。", "untrusted", False
            actual_sha = _sha256_regular_file(managed_bin, MAX_COMPOSE_DOWNLOAD_BYTES)
        except (OSError, SecurityBoundaryError) as exc:
            detail = exc.message if isinstance(exc, SecurityBoundaryError) else str(exc)
            return False, "", f"受管 Compose 二进制完整性校验失败：{detail}", "untrusted", False

        if actual_sha in self._backend._trusted_compose_sha256s:
            return True, actual_sha, "", "official_trusted", False

        loaded_meta = meta if meta is not None else self._load_compose_engine_meta()
        meta_source = str((loaded_meta or {}).get("digestTrustSource") or "").strip()
        meta_sha = str((loaded_meta or {}).get("sha256") or "").strip().lower()
        if (
            meta_source in ("host_privileged_user_sha256", "host_privileged_recorded_sha256")
            and SHA256_HEX_RE.fullmatch(meta_sha)
            and hmac.compare_digest(actual_sha, meta_sha)
        ):
            if self._backend.is_host_privilege_enabled():
                return True, actual_sha, "", meta_source, True
            return (
                False,
                actual_sha,
                "当前受管 Compose 二进制为宿主级非官方版本；宿主级权限模式已关闭或被撤销，已禁止探测与执行（请重新开启宿主级模式、安装官方版本或卸载受管引擎）。",
                meta_source,
                True,
            )

        return (
            False,
            actual_sha,
            "受管 Compose 二进制 SHA-256 未匹配当前普通模式官方可信摘要或已登记元数据，已拒绝探测与执行；请重新安装官方版本或卸载受管引擎。",
            "untrusted",
            False,
        )

    @staticmethod
    def _lstat_cache_fingerprint(path: Path) -> tuple[Any, ...] | None:
        try:
            st = path.lstat()
        except OSError:
            return None
        return (
            st.st_dev,
            st.st_ino,
            st.st_size,
            st.st_mtime_ns,
            st.st_ctime_ns,
            st.st_mode,
            st.st_uid,
            st.st_gid,
        )

    def _compose_probe_cache_key(self) -> tuple[Any, ...]:
        managed_bin = self._managed_compose_bin_path()
        try:
            managed_exec = os.access(managed_bin, os.X_OK)
        except OSError:
            managed_exec = False
        native_bin = (self._backend._native_compose_plugin_finder() or "").strip()
        ext_bin = (self._backend._external_compose_which() or "").strip()
        return (
            self._lstat_cache_fingerprint(self._backend.compose_bin_dir),
            self._lstat_cache_fingerprint(managed_bin),
            managed_exec,
            self._lstat_cache_fingerprint(self._backend.compose_meta_file),
            bool(self._backend.is_host_privilege_enabled()),
            native_bin,
            self._lstat_cache_fingerprint(Path(native_bin)) if native_bin else None,
            ext_bin,
            self._lstat_cache_fingerprint(Path(ext_bin)) if ext_bin else None,
        )

    def _probe_compose_engine(self, *, force: bool = False) -> tuple[dict[str, Any], list[str] | None, str]:
        with self._backend._managed_probe_lock:
            cache_key = self._compose_probe_cache_key()
            now = self._backend.monotonic_clock()
            cached = self._backend._compose_probe_cache
            if (
                not force
                and cached is not None
                and self._backend._compose_probe_cache_ttl_sec > 0.0
                and cached[0] == cache_key
                and 0.0 <= (now - cached[1]) < self._backend._compose_probe_cache_ttl_sec
            ):
                payload, cmd_prefix, err_text = cached[2]
                return (
                    copy.deepcopy(payload),
                    list(cmd_prefix) if cmd_prefix is not None else None,
                    err_text,
                )
            result = self._probe_installed_engines()
            post_key = self._compose_probe_cache_key()
            if self._backend._compose_probe_cache_ttl_sec > 0.0 and post_key == cache_key:
                post_now = self._backend.monotonic_clock()
                self._backend._compose_probe_cache = (
                    post_key,
                    post_now,
                    (
                        copy.deepcopy(result[0]),
                        list(result[1]) if result[1] is not None else None,
                        result[2],
                    ),
                )
            else:
                self._backend._compose_probe_cache = None
            return result

    def _probe_installed_engines(self) -> tuple[dict[str, Any], list[str] | None, str]:
        def probe_version(binary: str) -> tuple[int, str, str]:
            try:
                return self._backend.cmd_runner([binary, "version"], 10.0)
            except (SecurityBoundaryError, OSError):
                return -1, "", "Compose 候选无法运行"

        native_bin = (self._backend._native_compose_plugin_finder() or "").strip()
        native_rc, native_out, native_err = -1, "", ""
        if native_bin:
            native_rc, native_out, native_err = probe_version(native_bin)
        managed_bin = self._managed_compose_bin_path()
        managed_installed = self._is_managed_compose_regular_file()
        meta = self._load_compose_engine_meta() if managed_installed else None
        managed_trusted = False
        managed_actual_sha = ""
        managed_untrusted_reason = ""
        digest_trust_source = "untrusted"
        requires_host_priv = False
        if managed_installed:
            (
                managed_trusted,
                managed_actual_sha,
                managed_untrusted_reason,
                digest_trust_source,
                requires_host_priv,
            ) = self._verify_managed_compose_binary(meta=meta)
        base_payload: dict[str, Any] = {
            "available": False,
            "source": "missing",
            "version": "",
            "managedInstalled": managed_installed,
            "managedTrusted": managed_trusted if managed_installed else False,
            "managedUntrustedReason": managed_untrusted_reason if (managed_installed and not managed_trusted) else "",
            "managedDigestTrustSource": digest_trust_source if managed_installed else None,
            "managedRequiresHostPrivilege": requires_host_priv if managed_installed else False,
            "canUninstallManaged": managed_installed,
            "binaryPath": "",
            "managedBinaryPath": str(managed_bin),
            "defaultRelease": {
                "version": DEFAULT_COMPOSE_VERSION,
                "url": DEFAULT_COMPOSE_ARM64_URL,
                "sha256": DEFAULT_COMPOSE_ARM64_SHA256,
            },
        }
        if meta:
            base_payload["managedSourceMode"] = str(meta.get("sourceMode") or "official")
            base_payload["managedSha256"] = str(meta.get("sha256") or "")
        if managed_actual_sha:
            base_payload["managedSha256"] = managed_actual_sha

        if native_bin and native_rc == 0:
            payload = dict(base_payload)
            payload["available"] = True
            payload["source"] = "native_plugin"
            payload["version"] = _parse_compose_version_output(native_out)
            payload["binaryPath"] = native_bin
            return payload, [native_bin], ""

        if managed_installed and managed_trusted:
            m_rc, m_out, _ = probe_version(str(managed_bin))
            if m_rc == 0:
                payload = dict(base_payload)
                payload["available"] = True
                payload["source"] = "managed_binary"
                payload["version"] = _parse_compose_version_output(m_out) or str(
                    (meta or {}).get("version") or ""
                )
                payload["binaryPath"] = str(managed_bin)
                return payload, [str(managed_bin)], ""

        ext_bin = (self._backend._external_compose_which() or "").strip()
        if ext_bin:
            same_as_managed = False
            try:
                same_as_managed = Path(ext_bin).resolve() == managed_bin.resolve()
            except OSError:
                same_as_managed = ext_bin == str(managed_bin)
            if not same_as_managed and self._backend._trusted_host_compose_verifier(
                ext_bin,
                TRUSTED_EXTERNAL_COMPOSE_DIRS,
                exclude_dir=self._backend.compose_bin_dir,
            ):
                e_rc, e_out, _ = probe_version(ext_bin)
                if e_rc == 0:
                    payload = dict(base_payload)
                    payload["available"] = True
                    payload["source"] = "external_binary"
                    payload["version"] = _parse_compose_version_output(e_out)
                    payload["binaryPath"] = ext_bin
                    return payload, [ext_bin], ""

        return base_payload, None, native_err

    def detect_compose_engine(self, *, force: bool = False) -> dict[str, Any]:
        payload, _, _ = self._probe_compose_engine(force=force)
        if force:
            self._backend.invalidate_overview_cache()
        return payload

    @staticmethod
    def _build_compose_engine_confirm_error(
        *,
        url: str,
        sha256: str,
        trust_source: str,
        final_url: str | None = None,
        previous_confirmed_sha256: str | None = None,
    ) -> HostPrivilegeConfirmationRequired:
        is_user_sha = trust_source == "host_privileged_user_sha256"
        items = [
            f"下载地址: {final_url or url}",
            (f"用户预期 SHA-256: {sha256}" if is_user_sha else f"实测落盘 SHA-256: {sha256}"),
            (
                "信任级别: host_privileged_user_sha256（仅校验下载一致性，不能独立证明发布者可信）"
                if is_user_sha
                else "信任级别: host_privileged_recorded_sha256（自动记录落盘指纹防篡改，不验证发布者真实性）"
            ),
        ]
        if not is_user_sha and previous_confirmed_sha256:
            items.append(
                f"注意：本次重新下载得到的实测摘要与此前确认值 ({previous_confirmed_sha256}) 不一致，已中止执行并要求重新确认"
            )
        title = (
            "安装非官方摘要的自定义 Compose 二进制（用户提供 SHA-256）"
            if is_user_sha
            else "安装非官方摘要的自定义 Compose 二进制（自动记录实际 SHA-256）"
        )
        extra: dict[str, Any] = {
            "sourceMode": "custom",
            "url": url,
            "digestTrustSource": trust_source,
        }
        if is_user_sha:
            extra["requestedSha256"] = sha256
        else:
            extra["actualSha256"] = sha256
            if previous_confirmed_sha256:
                extra["previousConfirmedSha256"] = previous_confirmed_sha256
            if final_url:
                extra["finalUrl"] = final_url
        return HostPrivilegeConfirmationRequired(
            "该自定义 Compose 二进制未匹配项目官方可信摘要，请确认高风险宿主机可执行文件来源后继续安装",
            findings=[
                {
                    "category": "custom_compose_binary",
                    "title": title,
                    "summary": "在宿主机安装并执行非官方锁定 SHA-256 的 Compose 二进制属于宿主级权限能力；撤销宿主级授权后将立即禁止继续使用。",
                    "items": items,
                    "highRisk": True,
                }
            ],
            warning=HOST_PRIVILEGE_BOUNDARY_WARNING,
            action_kind="compose_engine_install",
            extra=extra,
        )

    def _validate_compose_install_request(
        self,
        *,
        source_mode: str,
        custom_url: str,
        expected_sha256: str,
        confirm_host_privilege: bool,
        confirmed_sha256: str = "",
    ) -> tuple[str, str, str | None, str | None]:
        mode = (source_mode or "official").strip().lower()
        if mode not in ("official", "custom"):
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_SOURCE_MODE",
                "安装源模式仅支持 official 或 custom",
                int(HTTPStatus.BAD_REQUEST),
            )
        target_url = (custom_url or "").strip()
        if mode == "official" and not target_url:
            return mode, DEFAULT_COMPOSE_ARM64_URL, DEFAULT_COMPOSE_ARM64_SHA256, None
        mode = "custom"
        validate_compose_download_url(target_url, resolve_dns=False)
        requested_sha256 = normalize_optional_sha256(expected_sha256)
        norm_confirmed_sha = normalize_optional_sha256(confirmed_sha256)
        if requested_sha256 is not None and requested_sha256.lower() not in self._backend._trusted_compose_sha256s:
            if not self._backend.is_host_privilege_enabled():
                raise SecurityBoundaryError(
                    "COMPOSE_UNTRUSTED_DIGEST",
                    "普通编排模式仅允许安装匹配项目官方可信 SHA-256 的 Compose 镜像源二进制（其他来源或自定义版本须先通过 root SSH 开启宿主级权限模式）",
                    int(HTTPStatus.FORBIDDEN),
                )
            if not confirm_host_privilege:
                raise self._build_compose_engine_confirm_error(
                    url=target_url,
                    sha256=requested_sha256.lower(),
                    trust_source="host_privileged_user_sha256",
                )
        return mode, target_url, requested_sha256, norm_confirmed_sha

    def _download_compose_candidate(
        self, target_url: str, tmp_bin: Path, op_id: str, source_detail: str, expected_sha256: str | None,
    ) -> tuple[str, int, str]:
        def report_progress(done: int, total: int | None) -> None:
            detail = f"{source_detail} · 已下载 {format_progress_bytes(done)}"
            percent = None
            if total:
                percent = round(min(99.0, done * 100.0 / total), 1)
                detail += f" / {format_progress_bytes(total)} ({percent:.0f}%)"
            self._backend._operation_service._update_operation_progress(
                op_id, stage="下载 Compose 二进制",
                progress_mode="determinate" if percent is not None else "indeterminate",
                percent=percent, detail=detail,
            )

        self._backend._operation_service._update_operation_progress(
            op_id, stage="下载 Compose 二进制", progress_mode="indeterminate", detail=source_detail,
        )
        if self._backend._compose_downloader is None:
            received_sha, size, final_url = download_compose_binary_to_file(
                target_url, tmp_bin, MAX_COMPOSE_DOWNLOAD_BYTES,
                dns_resolver=self._backend._compose_dns_resolver, progress_cb=report_progress,
            )
        else:
            received_sha, size, final_url = self._backend._compose_downloader(target_url, tmp_bin, MAX_COMPOSE_DOWNLOAD_BYTES)

        self._backend._operation_service._update_operation_progress(
            op_id, stage="校验 SHA-256 与 ELF64 架构头", progress_mode="indeterminate", detail=source_detail,
        )
        on_disk_sha = _sha256_regular_file(tmp_bin, MAX_COMPOSE_DOWNLOAD_BYTES)
        if on_disk_sha != received_sha.lower() or (expected_sha256 is not None and on_disk_sha != expected_sha256):
            raise SecurityBoundaryError(
                "COMPOSE_SHA256_MISMATCH", "下载的 Compose 二进制未通过 SHA-256 校验", int(HTTPStatus.BAD_REQUEST),
            )
        return on_disk_sha, size, final_url

    def install_compose_engine(
        self,
        *,
        source_mode: str = "official",
        custom_url: str = "",
        expected_sha256: str = "",
        confirm_host_privilege: bool = False,
        confirmed_sha256: str = "",
        _operation_id: str | None = None,
        _lock_held: bool = False,
    ) -> dict[str, Any]:
        mode, target_url, requested_sha256, norm_confirmed_sha = self._validate_compose_install_request(
            source_mode=source_mode,
            custom_url=custom_url,
            expected_sha256=expected_sha256,
            confirm_host_privilege=confirm_host_privilege,
            confirmed_sha256=confirmed_sha256,
        )

        if not _lock_held:
            acquired = self._backend._compose_engine_lock.acquire(blocking=False)
            if not acquired:
                active_view = self._backend._operation_service._find_active_operation(kinds=("compose_engine_install",))
                raise OperationConflictError(
                    "COMPOSE_ENGINE_BUSY",
                    "当前已有 Compose 引擎安装或卸载任务正在执行，请稍后再试",
                    int(HTTPStatus.TOO_MANY_REQUESTS),
                    active_operation=active_view,
                )

        op_id = _operation_id
        owns_op = False
        tmp_bin: Path | None = None
        result = None
        failure = None
        try:
            if op_id is None:
                op_id, _ = self._backend._operation_service._create_operation(kind="compose_engine_install", target=mode)
                owns_op = True
        except Exception:
            if not _lock_held:
                self._backend._compose_engine_lock.release()
            raise

        try:
            self._backend._operation_service._update_operation_progress(
                op_id,
                stage="校验下载地址与目录",
                progress_mode="indeterminate",
                detail=f"安装源模式：{mode}",
            )
            if self._backend.compose_bin_dir.is_symlink():
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "受管 Compose 目录不能为符号链接",
                    int(HTTPStatus.BAD_REQUEST),
                )
            bin_dir = ensure_private_dir(self._backend.compose_bin_dir, mode=0o755)
            managed_bin = bin_dir / "docker-compose"
            if managed_bin.is_symlink():
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "受管 Compose 目标文件不能为符号链接",
                    int(HTTPStatus.BAD_REQUEST),
                )
            tmp_bin = bin_dir / f".docker-compose.download.{secrets.token_hex(6)}.tmp"
            if mode == "official":
                self._backend._operation_service._update_operation_progress(
                    op_id, stage="探测 Compose 下载源", progress_mode="indeterminate",
                    detail="正在从 NAS 并发试读 GitHub 和 DaoCloud 的 ARM64 安装文件",
                )
                candidates = select_compose_download_sources(dns_resolver=self._backend._compose_dns_resolver)
            else:
                candidates = [target_url]

            failure_notes: list[str] = []
            for target_url in candidates:
                source_name = COMPOSE_DOWNLOAD_SOURCES[target_url] if mode == "official" else "自定义地址"
                source_detail = (f"下载源：{source_name}" if not failure_notes
                                 else "；".join([*failure_notes, f"已切换至 {source_name}"]))
                try:
                    on_disk_sha, downloaded_bytes, final_url = self._download_compose_candidate(
                        target_url, tmp_bin, op_id, source_detail, requested_sha256,
                    )
                    break
                except SecurityBoundaryError as exc:
                    if mode != "official" or exc.code not in {
                        "COMPOSE_DOWNLOAD_FAILED", "COMPOSE_DOWNLOAD_TOO_LARGE", "COMPOSE_TLS_VERIFY_FAILED",
                        "COMPOSE_SHA256_MISMATCH", "SSRF_DOWNLOAD_DENIED", "INVALID_COMPOSE_URL",
                    }:
                        raise
                    failure_notes.append(f"{source_name} 下载失败：{exc.message}")
                    if target_url == candidates[-1]:
                        raise SecurityBoundaryError(exc.code, "；".join(failure_notes), exc.status) from exc
                    tmp_bin.unlink(missing_ok=True)

            if on_disk_sha in self._backend._trusted_compose_sha256s:
                digest_trust_source = "official_trusted"
            elif mode == "custom" and requested_sha256 is not None:
                if not self._backend.is_host_privilege_enabled():
                    raise SecurityBoundaryError(
                        "HOST_PRIVILEGE_REQUIRED",
                        "宿主级权限模式已关闭或被撤销，已中止安装并清理临时文件",
                        int(HTTPStatus.FORBIDDEN),
                    )
                digest_trust_source = "host_privileged_user_sha256"
            else:
                if mode == "official" or not self._backend.is_host_privilege_enabled():
                    raise SecurityBoundaryError(
                        "COMPOSE_SHA256_MISMATCH",
                        "下载的 Compose 二进制未通过官方可信 SHA-256 校验，已中止安装并清理临时文件",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                verify_elf64_aarch64_binary(tmp_bin)
                if (
                    not confirm_host_privilege
                    or norm_confirmed_sha is None
                    or not hmac.compare_digest(on_disk_sha, norm_confirmed_sha)
                ):
                    raise self._build_compose_engine_confirm_error(
                        url=target_url,
                        sha256=on_disk_sha,
                        trust_source="host_privileged_recorded_sha256",
                        final_url=final_url,
                        previous_confirmed_sha256=(
                            norm_confirmed_sha
                            if (confirm_host_privilege and norm_confirmed_sha is not None)
                            else None
                        ),
                    )
                digest_trust_source = "host_privileged_recorded_sha256"

            verify_elf64_aarch64_binary(tmp_bin)
            os.chmod(tmp_bin, 0o755)

            if digest_trust_source != "official_trusted" and not self._backend.is_host_privilege_enabled():
                raise SecurityBoundaryError(
                    "HOST_PRIVILEGE_REQUIRED",
                    "宿主级权限模式已在执行冒烟检查前关闭或撤销，已中止执行非官方 Compose 二进制",
                    int(HTTPStatus.FORBIDDEN),
                )

            self._backend._operation_service._update_operation_progress(
                op_id,
                stage="冒烟验证并原子落盘",
                progress_mode="indeterminate",
                detail=f"{source_detail} · 正在验证 Compose 版本",
            )
            smoke_rc, smoke_out, smoke_err = self._backend.cmd_runner([str(tmp_bin), "version"], 15.0)
            if smoke_rc != 0:
                detail = (smoke_err or smoke_out or "").strip()[:200]
                raise SecurityBoundaryError(
                    "COMPOSE_ENGINE_SMOKE_FAILED",
                    f"受管 Compose 二进制冒烟检查失败（version 退出码 {smoke_rc}）{f': {detail}' if detail else ''}",
                    int(HTTPStatus.UNPROCESSABLE_ENTITY),
                )

            with self._backend._managed_probe_lock:
                if digest_trust_source != "official_trusted" and not self._backend.is_host_privilege_enabled():
                    raise SecurityBoundaryError(
                        "HOST_PRIVILEGE_REQUIRED",
                        "宿主级权限模式已在落盘前关闭或撤销，已中止写入非官方 Compose 二进制",
                        int(HTTPStatus.FORBIDDEN),
                    )

                if managed_bin.is_symlink():
                    raise SecurityBoundaryError(
                        "SYMLINK_FORBIDDEN",
                        "受管 Compose 目标文件不能为符号链接",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                os.replace(tmp_bin, managed_bin)
                tmp_bin = None
                installed_ver = _parse_compose_version_output(smoke_out) or (
                    DEFAULT_COMPOSE_VERSION if mode == "official" else ""
                )
                atomic_write_private_json(
                    self._backend.compose_meta_file,
                    {
                        "sourceMode": mode,
                        "url": target_url,
                        "finalUrl": final_url,
                        "sha256": on_disk_sha,
                        "digestTrustSource": digest_trust_source,
                        "bytes": int(downloaded_bytes),
                        "version": installed_ver,
                        "binaryPath": str(managed_bin),
                        "installedAtMs": int(self._backend.wall_clock() * 1000),
                    },
                    mode=0o600,
                )
                self._backend._compose_probe_cache = None
            self._backend.invalidate_overview_cache()
            engine_status = self.detect_compose_engine()
            self._backend._operation_service._update_operation_progress(op_id, detail=f"{source_detail} · 已通过 SHA-256、架构和版本验证")
            result = {
                "ok": True,
                "composeEngine": engine_status,
                "installedVersion": installed_ver,
                "sha256": on_disk_sha,
                "digestTrustSource": digest_trust_source,
                "bytes": int(downloaded_bytes),
                "operationId": op_id,
                "operationStatus": "succeeded",
            }
            return result
        except Exception as exc:
            failure = exc
            raise
        finally:
            if tmp_bin is not None:
                try:
                    if not tmp_bin.is_symlink():
                        tmp_bin.unlink(missing_ok=True)
                except OSError:
                    pass
            if not _lock_held:
                self._backend._compose_engine_lock.release()
            if owns_op:
                if failure is not None:
                    self._backend._operation_service._finish_operation_error(op_id, failure)
                elif result is not None:
                    self._backend._operation_service._finish_operation_success(op_id, result)

    def start_compose_engine_install_operation(
        self,
        *,
        source_mode: str = "official",
        custom_url: str = "",
        expected_sha256: str = "",
        confirm_host_privilege: bool = False,
        confirmed_sha256: str = "",
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        mode, _, _, _ = self._validate_compose_install_request(
            source_mode=source_mode,
            custom_url=custom_url,
            expected_sha256=expected_sha256,
            confirm_host_privilege=confirm_host_privilege,
            confirmed_sha256=confirmed_sha256,
        )
        if not self._backend._compose_engine_lock.acquire(blocking=False):
            active_view = self._backend._operation_service._find_active_operation(kinds=("compose_engine_install",))
            raise OperationConflictError(
                "COMPOSE_ENGINE_BUSY",
                "当前已有 Compose 引擎安装或卸载任务正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._backend._operation_service._run_tracked_operation(
            kind="compose_engine_install",
            target=mode,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._backend._compose_engine_lock.release,
            runner_fn=lambda op_id: self.install_compose_engine(
                source_mode=mode,
                custom_url=custom_url,
                expected_sha256=expected_sha256,
                confirm_host_privilege=confirm_host_privilege,
                confirmed_sha256=confirmed_sha256,
                _operation_id=op_id,
                _lock_held=True,
            ),
        )

    def uninstall_compose_engine(self) -> dict[str, Any]:
        acquired = self._backend._compose_engine_lock.acquire(blocking=False)
        if not acquired:
            active_view = self._backend._operation_service._find_active_operation(kinds=("compose_engine_install",))
            raise OperationConflictError(
                "COMPOSE_ENGINE_BUSY",
                "当前已有 Compose 引擎安装或卸载任务正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        try:
            if self._backend.compose_bin_dir.is_symlink():
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "受管 Compose 目录不能为符号链接",
                    int(HTTPStatus.BAD_REQUEST),
                )
            managed_bin = self._managed_compose_bin_path()
            if managed_bin.is_symlink():
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "受管 Compose 目标文件为符号链接，已拒绝卸载",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if not managed_bin.is_file():
                raise SecurityBoundaryError(
                    "COMPOSE_ENGINE_NOT_MANAGED",
                    "当前不存在由本面板受管的 Compose 二进制文件（系统/原生引擎不可通过此处卸载）",
                    int(HTTPStatus.CONFLICT),
                )
            with self._backend._managed_probe_lock:
                managed_bin.unlink()
                if not self._backend.compose_meta_file.is_symlink():
                    self._backend.compose_meta_file.unlink(missing_ok=True)
                self._backend._compose_probe_cache = None
            self._backend.invalidate_overview_cache()
            return {
                "ok": True,
                "removed": True,
                "composeEngine": self.detect_compose_engine(),
            }
        finally:
            self._backend._compose_engine_lock.release()
