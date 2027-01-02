"""Docker image inventory, metadata persistence, pull progress, and removal."""

from __future__ import annotations

import logging
from hub.operations import DockerPullProgressParser, run_streaming_command
from hub.security import atomic_write_private_json, read_private_json
from .cli_errors import _default_cmd_runner, _strip_docker_io_prefix

import datetime
import json
import re
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from hub.operations import (
    OperationConflictError,
)
from hub.security import SecurityBoundaryError

from .cli_errors import (
    IMAGE_REF_RE,
    VALID_IMAGE_SORTS,
    _dk_log,
    _normalize_image_ref_key,
    _sanitized_docker_subprocess_env,
    classify_docker_cli_error,
)

if TYPE_CHECKING:
    from .backend import DockerCtlBackend


_DOCKER_TS_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})[T ](?P<time>\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<frac>\d+))?"
    r"(?:\s*(?P<tz>[Zz]|[+-]\d{2}:?\d{2}))?"
    r"(?:\s+[A-Za-z0-9_/+.:=-]+)*$"
)


def _parse_iso_timestamp_ms(raw_ts: str) -> int:
    cleaned = (raw_ts or "").strip()
    if not cleaned:
        return 0
    try:
        # Handle Docker timestamps like "2026-11-02 10:20:30 +0800 CST" and ISO-8601
        m = _DOCKER_TS_RE.fullmatch(cleaned)
        if m is not None:
            frac = m.group("frac")
            micro_part = f".{frac[:6].ljust(6, '0')}" if frac else ""
            tz = m.group("tz") or ""
            if tz.upper() == "Z":
                tz_part = "+00:00"
            elif tz and ":" not in tz:
                tz_part = f"{tz[:3]}:{tz[3:]}"
            else:
                tz_part = tz
            iso_part = f"{m.group('date')}T{m.group('time')}{micro_part}{tz_part}"
        else:
            iso_part = cleaned
        dt = datetime.datetime.fromisoformat(iso_part)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0



class DockerImageService:
    """Manage Docker images, metadata, pulls, and removals."""

    def __init__(self, backend: DockerCtlBackend) -> None:
        self._backend = backend

    def _load_image_meta(self) -> dict[str, int]:
        loaded = read_private_json(self._backend.image_meta_file, default={})
        if isinstance(loaded, dict):
            return {k: v for k, v in loaded.items() if isinstance(k, str) and type(v) is int}
        return {}

    def _save_image_meta_locked(self) -> None:
        atomic_write_private_json(self._backend.image_meta_file, self._backend._pulled_at_map, mode=0o600)

    def _fetch_raw_images_output(self) -> str:
        rc, out, err = self._backend.cmd_runner([self._backend.docker_bin, "images", "--no-trunc", "--format", "{{json .}}"], 15.0)
        if rc != 0:
            raise classify_docker_cli_error(err, "DAEMON_UNAVAILABLE")
        return out

    def list_images(
        self,
        sort_order: str = "pulled_desc",
        containers_snapshot: list[dict[str, Any]] | None = None,
        *,
        prune_missing_meta: bool = False,
        raw_images_output: str | None = None,
    ) -> list[dict[str, Any]]:
        if sort_order not in VALID_IMAGE_SORTS:
            raise SecurityBoundaryError("INVALID_SORT_ORDER", "不支持的镜像排序方式", int(HTTPStatus.BAD_REQUEST))
        containers = self._backend.list_containers() if containers_snapshot is None else containers_snapshot
        used_images = {c.get("imageId") or c["image"] for c in containers}
        norm_used: set[str] = set()
        digest_repo_used: set[str] = set()
        for u_img in used_images:
            u_clean = str(u_img or "").strip()
            if not u_clean:
                continue
            norm_used.add(u_clean)
            norm_used.add(_strip_docker_io_prefix(u_clean))
            if "@" in u_clean:
                u_no_digest, u_digest = u_clean.split("@", 1)
                if u_digest:
                    norm_used.add(u_digest)
                u_short_no_digest = _strip_docker_io_prefix(u_no_digest)
                if ":" in u_short_no_digest.split("/")[-1]:
                    if u_no_digest:
                        norm_used.add(u_no_digest)
                    if u_short_no_digest:
                        norm_used.add(u_short_no_digest)
                else:
                    if u_no_digest:
                        digest_repo_used.add(u_no_digest)
                    if u_short_no_digest:
                        digest_repo_used.add(u_short_no_digest)

        with self._backend._lock:
            pre_images_meta_keys = set(self._backend._pulled_at_map.keys())
        out = self._fetch_raw_images_output() if raw_images_output is None else raw_images_output

        now_ms = int(self._backend.wall_clock() * 1000)
        images: list[dict[str, Any]] = []
        dirty_meta = False
        live_meta_keys: set[str] = set()
        with self._backend._lock:
            for line in out.splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except ValueError as exc:
                    raise SecurityBoundaryError(
                        "DAEMON_UNAVAILABLE",
                        "Docker 守护进程返回了无效的镜像列表数据",
                        int(HTTPStatus.BAD_GATEWAY),
                    ) from exc
                if not isinstance(item, dict):
                    continue
                img_id = str(item.get("ID") or "").strip()
                repo = str(item.get("Repository") or "<none>").strip()
                raw_tag = str(item.get("Tag") or "").strip()
                tag = raw_tag or ("<none>" if repo == "<none>" else "latest")
                repo_short = _strip_docker_io_prefix(repo)
                ref_key = f"{repo}:{tag}"
                short_ref_key = f"{repo_short}:{tag}"
                if img_id:
                    live_meta_keys.add(img_id)
                if repo != "<none>" and tag != "<none>":
                    live_meta_keys.add(ref_key)
                    live_meta_keys.add(short_ref_key)
                elif repo != "<none>":
                    live_meta_keys.add(f"{repo_short}:<none>")
                created_at_str = str(item.get("CreatedAt") or "")
                created_ms = _parse_iso_timestamp_ms(created_at_str) or now_ms
                meta_candidates = [ref_key, short_ref_key]
                if repo != "<none>" and tag == "<none>":
                    meta_candidates.extend([f"{repo}:<none>", f"{repo_short}:<none>"])
                matched_meta_key = next((ck for ck in meta_candidates if ck in self._backend._pulled_at_map), None)
                if matched_meta_key is not None:
                    pulled_ms = int(self._backend._pulled_at_map.pop(matched_meta_key))
                    if img_id:
                        self._backend._pulled_at_map[img_id] = pulled_ms
                    dirty_meta = True
                elif img_id in self._backend._pulled_at_map:
                    pulled_ms = int(self._backend._pulled_at_map[img_id])
                else:
                    pulled_ms = created_ms

                raw_hex_id = img_id.removeprefix("sha256:")
                in_use = (
                    (repo != "<none>" and tag != "<none>" and (ref_key in norm_used or short_ref_key in norm_used))
                    or (repo != "<none>" and tag == "latest" and (repo in norm_used or repo_short in norm_used))
                    or (repo != "<none>" and tag == "<none>" and (repo in digest_repo_used or repo_short in digest_repo_used))
                    or bool(img_id and img_id in norm_used)
                    or bool(raw_hex_id and (raw_hex_id in norm_used or raw_hex_id[:12] in norm_used))
                )
                images.append(
                    {
                        "id": img_id[:19] if img_id.startswith("sha256:") else img_id[:12],
                        "repository": repo,
                        "tag": tag,
                        "sizeText": str(item.get("Size") or "0 B"),
                        "pulledAtMs": pulled_ms,
                        "createdAtMs": created_ms,
                        "pulledAtLabel": datetime.datetime.fromtimestamp(
                            pulled_ms / 1000.0, tz=datetime.timezone.utc
                        ).strftime("%Y-%m-%d %H:%M UTC"),
                        "createdAtLabel": str(item.get("CreatedSince") or created_at_str or "--"),
                        "inUse": in_use,
                    }
                )
            if prune_missing_meta:
                stale_keys = [
                    k
                    for k in self._backend._pulled_at_map
                    if k in pre_images_meta_keys and k not in live_meta_keys
                ]
                if stale_keys:
                    for k in stale_keys:
                        self._backend._pulled_at_map.pop(k, None)
                    dirty_meta = True
            if dirty_meta:
                self._save_image_meta_locked()

        if sort_order == "pulled_desc":
            images.sort(key=lambda x: x["pulledAtMs"], reverse=True)
        elif sort_order == "pulled_asc":
            images.sort(key=lambda x: x["pulledAtMs"])
        else:
            images.sort(key=lambda x: x["createdAtMs"], reverse=True)
        return images

    def _pull_docker_image_with_progress(
        self,
        cleaned_ref: str,
        op_id: str | None,
    ) -> str:
        parser = DockerPullProgressParser()
        last_emit = [0.0]

        def _on_pull_chunk(stream_name: str, chunk: str) -> None:
            snap = parser.feed_text(chunk, stream=stream_name)
            if snap is None:
                return
            now_mono = self._backend.monotonic_clock()
            if now_mono - last_emit[0] < 0.2:
                return
            last_emit[0] = now_mono
            self._backend._operation_service._update_operation_progress(
                op_id,
                stage=snap["stage"],
                progress_mode=snap["progressMode"],
                percent=snap["percent"],
                detail=snap["detail"],
            )

        self._backend._operation_service._update_operation_progress(
            op_id,
            stage="连接镜像仓库并拉取镜像层",
            progress_mode="indeterminate",
            detail=f"目标镜像：{cleaned_ref}",
        )
        if self._backend.cmd_runner is _default_cmd_runner:
            rc, out, err = run_streaming_command(
                [self._backend.docker_bin, "pull", cleaned_ref],
                180.0,
                env=_sanitized_docker_subprocess_env(),
                on_output_chunk=_on_pull_chunk,
                missing_bin_code="DAEMON_UNAVAILABLE",
                missing_bin_message="未找到宿主机 Docker 客户端二进制或守护进程尚未就绪",
                timeout_code="PULL_TIMEOUT",
                timeout_message="容器引擎或远端镜像仓库响应超时，请检查网络连接后重试",
            )
        else:
            rc, out, err = self._backend.cmd_runner([self._backend.docker_bin, "pull", cleaned_ref], 180.0)
            if out:
                parser.feed_text(out, stream="stdout")
            if err:
                parser.feed_text(err, stream="stderr")
        final_snap = parser.flush() or parser.snapshot()
        if final_snap["progressMode"] == "determinate":
            self._backend._operation_service._update_operation_progress(
                op_id,
                stage=final_snap["stage"],
                progress_mode=final_snap["progressMode"],
                percent=final_snap["percent"],
                detail=final_snap["detail"],
            )
        if rc != 0:
            raise classify_docker_cli_error(err or out, "PULL_FAILED")
        now_ms = int(self._backend.wall_clock() * 1000)
        norm_ref = _normalize_image_ref_key(cleaned_ref)
        with self._backend._lock:
            self._backend._pulled_at_map[norm_ref] = now_ms
            self._save_image_meta_locked()
        return norm_ref

    def pull_image(
        self,
        *,
        image_ref: str,
        _operation_id: str | None = None,
        _semaphore_held: bool = False,
    ) -> dict[str, Any]:
        cleaned_ref = (image_ref or "").strip()
        if not IMAGE_REF_RE.fullmatch(cleaned_ref) or cleaned_ref.startswith("-"):
            raise SecurityBoundaryError("INVALID_IMAGE_REF", "镜像名称或标签格式非法", int(HTTPStatus.BAD_REQUEST))
        if not _semaphore_held and not self._backend._pull_semaphore.acquire(timeout=0.01):
            active_view = self._backend._operation_service._find_active_operation(kinds=("pull_image", "compose_up", "container_upgrade"))
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排部署任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        op_id = _operation_id
        owns_op = False
        try:
            if op_id is None:
                op_id, _ = self._backend._operation_service._create_operation(kind="pull_image", target=cleaned_ref)
                owns_op = True
            try:
                norm_ref = self._pull_docker_image_with_progress(cleaned_ref, op_id)
                self._backend._operation_service._update_operation_progress(
                    op_id,
                    stage="更新本地镜像索引",
                    progress_mode="determinate",
                    percent=100.0,
                    detail=f"镜像 {norm_ref} 拉取完成",
                )
                res = {
                    "ok": True,
                    "pulledImage": norm_ref,
                    "images": self.list_images("pulled_desc"),
                    "operationId": op_id,
                    "operationStatus": "succeeded",
                }
                if owns_op:
                    self._backend._operation_service._finish_operation_success(op_id, res)
                _dk_log(logging.INFO, "image_pull_ok", image=norm_ref)
                return res
            except Exception as exc:
                _dk_log(
                    logging.ERROR,
                    "image_pull_failed",
                    image=cleaned_ref,
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                )
                if owns_op and op_id is not None:
                    self._backend._operation_service._finish_operation_error(op_id, exc)
                raise
        finally:
            if not _semaphore_held:
                self._backend._pull_semaphore.release()

    def start_pull_image_operation(
        self,
        *,
        image_ref: str,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        cleaned_ref = (image_ref or "").strip()
        if not IMAGE_REF_RE.fullmatch(cleaned_ref) or cleaned_ref.startswith("-"):
            raise SecurityBoundaryError("INVALID_IMAGE_REF", "镜像名称或标签格式非法", int(HTTPStatus.BAD_REQUEST))
        if not self._backend._pull_semaphore.acquire(timeout=0.01):
            active_view = self._backend._operation_service._find_active_operation(kinds=("pull_image", "compose_up", "container_upgrade"))
            raise OperationConflictError(
                "PULL_IN_PROGRESS",
                "当前已有镜像拉取、容器升级或编排部署任务正在占用网络与存储带宽，请等待其完成后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
                active_operation=active_view,
            )
        return self._backend._operation_service._run_tracked_operation(
            kind="pull_image",
            target=cleaned_ref,
            wait_timeout_sec=wait_timeout_sec,
            release_slot=self._backend._pull_semaphore.release,
            runner_fn=lambda op_id: self.pull_image(
                image_ref=cleaned_ref,
                _operation_id=op_id,
                _semaphore_held=True,
            ),
        )

    def remove_image(self, *, image_ref: str) -> dict[str, Any]:
        cleaned_ref = (image_ref or "").strip()
        if not IMAGE_REF_RE.fullmatch(cleaned_ref) or cleaned_ref.startswith("-"):
            raise SecurityBoundaryError("INVALID_IMAGE_REF", "镜像标识格式非法", int(HTTPStatus.BAD_REQUEST))
        try:
            rc, _, err = self._backend.cmd_runner([self._backend.docker_bin, "rmi", cleaned_ref], 30.0)
            if rc != 0:
                if "conflict" in err.lower() and ("container" in err.lower() or "in use" in err.lower()):
                    raise SecurityBoundaryError("IMAGE_IN_USE", "镜像被容器占用，请先处理相关容器", 409)
                raise classify_docker_cli_error(err)
            norm_ref = _normalize_image_ref_key(cleaned_ref)
            hex_candidate = cleaned_ref.lower()
            is_hex_id_ref = bool(re.fullmatch(r"(?:sha256:)?[0-9a-f]{4,64}", hex_candidate))
            hex_prefix = hex_candidate.removeprefix("sha256:")
            with self._backend._lock:
                changed = False
                for key in (cleaned_ref, norm_ref, _strip_docker_io_prefix(cleaned_ref)):
                    if key in self._backend._pulled_at_map:
                        self._backend._pulled_at_map.pop(key, None)
                        changed = True
                if is_hex_id_ref:
                    for k in [
                        existing
                        for existing in self._backend._pulled_at_map
                        if existing == cleaned_ref
                        or (
                            existing.startswith("sha256:")
                            and existing.removeprefix("sha256:").lower().startswith(hex_prefix)
                        )
                    ]:
                        self._backend._pulled_at_map.pop(k, None)
                        changed = True
                if changed:
                    self._save_image_meta_locked()
            return {
                "ok": True,
                "removedImage": cleaned_ref,
                "images": self.list_images("pulled_desc", prune_missing_meta=True),
            }
        finally:
            self._backend.invalidate_overview_cache()
