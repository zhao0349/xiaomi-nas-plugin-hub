"""115 OpenAPI resumable and rapid upload implementation."""

from __future__ import annotations

from shared.plugin_families.cloudsync.ledger import _ShardedTransferLedger
from shared.plugin_families.cloudsync.policy import TRANSFER_CHUNK_BYTES

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

from shared.plugin_families.cloudsync.files import (
    _BoundedFileSliceReader,
    _collect_local_regular_files,
    _compute_file_sha1_and_pre128k_upper,
    _compute_range_sha1_upper,
)
from shared.plugin_families.cloudsync.io_guard import (
    TransferIoGuard,
    _confirm_remote_upload_entry,
    _file_identity_fields,
    _record_matches_file_identity,
    _require_same_file_path,
    _valid_sha1_upper,
)
from shared.plugin_families.cloudsync.policy import (
    CloudProviderError,
    _TransferJobAborted,
    _parse_provider_int,
    _safe_int,
)
from shared.plugin_families.cloudsync.transport import (
    _build_oss_v1_url_and_headers,
    _map_storage_http_error,
    _parse_oss_initiate_upload_id,
    _urlopen_transfer,
)
from .envelope import validate_115_api_envelope


class Open115UploadMixin:
    """Resumable OSS multipart and rapid-upload execution for 115 OpenAPI."""

    def execute_upload(
        self,
        *,
        access_token: str,
        host_nas_dir: Path,
        cloud_path: str,
        resume_offset_bytes: int,
        progress_callback: Callable[[int, int, bool], bool],
        upload_state_factory: Callable[[str], Path] | None,
        io_guard: TransferIoGuard | None = None,
        verify_content: bool = False,
        only_rel_paths: set[str] | None = None,
        finalize_progress: bool = True,
        skip_exclusion_record: bool = False,
    ) -> dict[str, Any]:
        guard = io_guard or TransferIoGuard()
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}

        def _on_local_excluded(rel_p: str, f_sz: int, reason: str) -> None:
            if not skip_exclusion_record:
                guard.record_transfer_event(
                    path=rel_p,
                    direction="upload",
                    status="skipped",
                    bytes_count=f_sz,
                    reason=reason,
                )

        local_entries = _collect_local_regular_files(
            host_nas_dir,
            filters=guard.filters,
            on_excluded=_on_local_excluded,
        )
        if only_rel_paths is not None:
            local_entries = [e for e in local_entries if e[0] in only_rel_paths]
        total_bytes = sum(sz for _, _, sz, _ in local_entries)
        root_cid = self._resolve_folder_cid(access_token, cloud_path, ensure_create=True)
        if not guard.is_live():
            return {"aborted": True, "offsetBytes": resume_offset_bytes}
        target_root_id = f"115:{root_cid}"

        committed_prev = guard.read_committed_upload_manifest(
            cloud_path=cloud_path,
            target_root_id=target_root_id,
            upload_state_factory=upload_state_factory,
        )
        ledger = guard.read_transfer_ledger(upload_state_factory=upload_state_factory)
        raw_completed = ledger.get("completedFiles") if isinstance(ledger.get("completedFiles"), dict) else {}
        raw_partials = ledger.get("partialFiles") if isinstance(ledger.get("partialFiles"), list) else []
        current_paths = {rel_p for rel_p, _, _, _ in local_entries}
        for stale_rel in raw_partials:
            if isinstance(stale_rel, str) and stale_rel not in current_paths:
                guard.clear_upload_state(f"115-up-{stale_rel}", upload_state_factory=upload_state_factory)
        active_partials: set[str] = {
            str(p) for p in raw_partials if isinstance(p, str) and p in current_paths
        }
        merged_completed_115 = {**committed_prev, **raw_completed}
        completed_files: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in merged_completed_115.items()
            if isinstance(k, str) and k in current_paths and isinstance(v, dict)
        }
        ledger_state = _ShardedTransferLedger(
            direction="upload",
            guard=guard,
            upload_state_factory=upload_state_factory,
            completed_files=completed_files,
            partial_files=active_partials,
        )
        if (
            any(k not in current_paths for k in raw_completed)
            or len(active_partials) != len(raw_partials)
            or (ledger.get("version") == 1 and raw_completed)
            or any(k in current_paths and k not in raw_completed for k in committed_prev)
        ):
            if not ledger_state.flush_all():
                return {"aborted": True, "offsetBytes": 0}

        with guard.bind_transfer_ledger(ledger_state):
            folder_cache: dict[str, str] = {"": root_cid}
            remote_dir_cache: dict[str, dict[str, Any]] = {}
            global_cursor = 0
            last_skip_pct = -1

            for rel_posix, file_path, file_size, file_identity in local_entries:
                if not guard.is_live():
                    return {"aborted": True, "offsetBytes": global_cursor}
                sess_key = f"115-up-{rel_posix}"
                saved_sess = (
                    guard.read_upload_state(sess_key, upload_state_factory=upload_state_factory)
                    if (rel_posix in active_partials or rel_posix not in completed_files)
                    else None
                )

                rel_obj = Path(rel_posix)
                parent_rel = rel_obj.parent.as_posix() if rel_obj.parent.as_posix() != "." else ""
                if parent_rel not in folder_cache:
                    sub_cloud = f"{cloud_path.rstrip('/')}/{parent_rel}"
                    folder_cache[parent_rel] = self._resolve_folder_cid(access_token, sub_cloud, ensure_create=True)
                    if not guard.is_live():
                        return {"aborted": True, "offsetBytes": global_cursor}
                target_cid = folder_cache[parent_rel]
                leaf_name = rel_obj.name

                # Fast-skip unchanged files in regular incremental runs using stored stat identity
                # + live remote confirmation without reading local bytes; explicit full content
                # verification (verify_content=True) always reads file bytes instead of trusting cache.
                done_rec = completed_files.get(rel_posix)
                done_sha1 = _valid_sha1_upper(done_rec.get("sha1")) if isinstance(done_rec, dict) else ""
                done_candidate = (
                    isinstance(done_rec, dict)
                    and not isinstance(saved_sess, dict)
                    and _safe_int(done_rec.get("size"), -1) == file_size
                    and bool(done_sha1)
                    and str(done_rec.get("parentDirId") or "") == target_cid
                )
                stat_matched = (
                    not verify_content
                    and done_candidate
                    and _record_matches_file_identity(done_rec, file_identity)
                )
                remote_confirmed = False
                if stat_matched:
                    assert isinstance(done_rec, dict)
                    if target_cid not in remote_dir_cache:
                        remote_dir_cache[target_cid] = self._list_remote_file_index(access_token, target_cid)
                        if not guard.is_live():
                            return {"aborted": True, "offsetBytes": global_cursor}
                    remote_confirmed = _confirm_remote_upload_entry(
                        remote_dir_cache[target_cid], done_rec, leaf_name, file_size, done_sha1
                    )
                if remote_confirmed:
                    _require_same_file_path(file_path, file_identity)
                    global_cursor += file_size
                    pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                    if pct_done != last_skip_pct:
                        last_skip_pct = pct_done
                        if not progress_callback(pct_done, global_cursor, False):
                            return {"aborted": True, "offsetBytes": global_cursor}
                    continue

                file_sha1, pre_sha1 = _compute_file_sha1_and_pre128k_upper(file_path, guard, file_identity)
                if done_candidate and not stat_matched and done_sha1 == file_sha1:
                    assert isinstance(done_rec, dict)
                    if target_cid not in remote_dir_cache:
                        remote_dir_cache[target_cid] = self._list_remote_file_index(access_token, target_cid)
                        if not guard.is_live():
                            return {"aborted": True, "offsetBytes": global_cursor}
                    if _confirm_remote_upload_entry(
                        remote_dir_cache[target_cid], done_rec, leaf_name, file_size, file_sha1
                    ):
                        refreshed_rec = {
                            **done_rec,
                            "sha1": file_sha1,
                            **_file_identity_fields(file_identity),
                        }
                        if not ledger_state.record_completed(rel_posix, refreshed_rec):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        global_cursor += file_size
                        pct_done = min(99, int(global_cursor * 100 // max(1, total_bytes)))
                        if pct_done != last_skip_pct:
                            last_skip_pct = pct_done
                            if not progress_callback(pct_done, global_cursor, False):
                                return {"aborted": True, "offsetBytes": global_cursor}
                        continue
                if rel_posix in completed_files:
                    if not ledger_state.remove_completed(rel_posix):
                        return {"aborted": True, "offsetBytes": global_cursor}

                resuming_multipart = (
                    isinstance(saved_sess, dict)
                    and saved_sess.get("sha1") == file_sha1
                    and _safe_int(saved_sess.get("fileSize"), -1) == file_size
                    and saved_sess.get("targetCid") == target_cid
                    and bool(saved_sess.get("uploadId"))
                )
                part_bytes = (
                    max(
                        TRANSFER_CHUNK_BYTES,
                        _parse_provider_int(
                            saved_sess.get("partBytes"),
                            field_name="partBytes",
                            default=self.part_bytes,
                        ),
                    )
                    if resuming_multipart and isinstance(saved_sess, dict)
                    else self.part_bytes
                )
                num_parts = max(1, (file_size + part_bytes - 1) // part_bytes) if file_size > 0 else 1
                completed_parts: dict[int, str] = {}
                completed_bytes_init = 0
                if resuming_multipart:
                    assert isinstance(saved_sess, dict)
                    raw_saved_parts = saved_sess.get("parts") or {}
                    if not isinstance(raw_saved_parts, dict):
                        raise CloudProviderError("provider_error", "115 续传分片记录格式非法")
                    completed_parts = {
                        _parse_provider_int(k, field_name="partNumber"): str(v)
                        for k, v in raw_saved_parts.items()
                    }
                    completed_bytes_init = sum(
                        min(part_bytes, max(0, file_size - (pnum - 1) * part_bytes))
                        for pnum in completed_parts
                        if 1 <= pnum <= num_parts
                    )
                init_offset = min(global_cursor + file_size, global_cursor + completed_bytes_init)
                pct_start = int(init_offset * 100 // max(1, total_bytes))
                if not progress_callback(min(99, pct_start), init_offset, False):
                    return {"aborted": True, "offsetBytes": init_offset}

                if resuming_multipart:
                    assert isinstance(saved_sess, dict)
                    pick_code = str(saved_sess.get("pickCode") or "")
                    try:
                        _, resume_data = self._request_115(
                            "POST",
                            "/open/upload/resume",
                            access_token,
                            form={
                                "file_size": str(file_size),
                                "target": f"U_1_{target_cid}",
                                "fileid": file_sha1,
                                "pick_code": pick_code,
                            },
                        )
                    except CloudProviderError as exc:
                        if exc.reason == "not_found":
                            guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                            active_partials.discard(rel_posix)
                            ledger_state.flush_header_if_changed()
                        raise
                    if not isinstance(resume_data, dict):
                        raise CloudProviderError("provider_error", "115 续传初始化响应格式非法")
                    bucket = str(resume_data.get("bucket") or saved_sess.get("bucket") or "").strip()
                    object_key = str(resume_data.get("object") or saved_sess.get("object") or "").strip()
                    cb_b64, cb_var_b64 = self._extract_callback_pair(resume_data.get("callback"))
                    upload_id = str(saved_sess["uploadId"])
                else:
                    init_form: dict[str, str] = {
                        "file_name": leaf_name,
                        "file_size": str(file_size),
                        "target": f"U_1_{target_cid}",
                        "fileid": file_sha1,
                        "preid": pre_sha1,
                    }
                    _, init_data = self._request_115("POST", "/open/upload/init", access_token, form=init_form)
                    if not isinstance(init_data, dict):
                        raise CloudProviderError("provider_error", "115 上传初始化响应格式非法")
                    init_status = _parse_provider_int(init_data.get("status"), field_name="status", default=0)

                    if init_status in (6, 7, 8):
                        sign_check = str(init_data.get("sign_check") or "").strip()
                        sign_key = str(init_data.get("sign_key") or "").strip()
                        if "-" not in sign_check or not sign_key:
                            raise CloudProviderError("provider_error", "115 二次签名挑战缺少 sign_check 或 sign_key")
                        s_raw, e_raw = sign_check.split("-", 1)
                        sign_val = _compute_range_sha1_upper(
                            file_path,
                            _parse_provider_int(s_raw, field_name="sign_check.start"),
                            _parse_provider_int(e_raw, field_name="sign_check.end"), guard, file_identity,
                        )
                        init_form["sign_key"] = sign_key
                        init_form["sign_val"] = sign_val
                        _, init_data = self._request_115("POST", "/open/upload/init", access_token, form=init_form)
                        if not isinstance(init_data, dict):
                            raise CloudProviderError("provider_error", "115 二次签名上传初始化响应格式非法")
                        init_status = _parse_provider_int(init_data.get("status"), field_name="status", default=0)

                    if init_status == 2:
                        # Server-confirmed rapid upload (秒传)
                        rapid_fid = str(init_data.get("file_id") or init_data.get("fid") or "").strip()
                        rec_115: dict[str, Any] = {
                            "size": file_size,
                            "sha1": file_sha1,
                            "parentDirId": target_cid,
                            **_file_identity_fields(file_identity),
                        }
                        if rapid_fid:
                            rec_115["remoteFileId"] = rapid_fid
                        guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                        active_partials.discard(rel_posix)
                        if not ledger_state.record_completed(rel_posix, rec_115):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        guard.record_transfer_event(
                            path=rel_posix,
                            direction="upload",
                            status="transferred",
                            bytes_count=file_size,
                        )
                        global_cursor += file_size
                        pct_rapid = int(global_cursor * 100 // max(1, total_bytes))
                        if not progress_callback(min(99, pct_rapid), global_cursor, False):
                            return {"aborted": True, "offsetBytes": global_cursor}
                        continue

                    if init_status != 1:
                        raise CloudProviderError("provider_error", f"115 上传初始化返回未知状态 status={init_status}")

                    bucket = str(init_data.get("bucket") or "").strip()
                    object_key = str(init_data.get("object") or "").strip()
                    pick_code = str(init_data.get("pick_code") or "").strip()
                    if not bucket or not object_key:
                        raise CloudProviderError("provider_error", "115 上传初始化缺少 bucket 或 object")
                    cb_b64, cb_var_b64 = self._extract_callback_pair(init_data.get("callback"))
                    upload_id = ""
                    completed_parts = {}

                sts = self._get_oss_sts_token(access_token)

                if file_size == 0:
                    put_url, put_headers = _build_oss_v1_url_and_headers(
                        endpoint=sts["endpoint"],
                        bucket=bucket,
                        object_key=object_key,
                        subresource="",
                        method="PUT",
                        access_key_id=sts["AccessKeyId"],
                        access_key_secret=sts["AccessKeySecret"],
                        security_token=sts["SecurityToken"],
                        content_type="application/octet-stream",
                        extra_oss_headers={"x-oss-callback": cb_b64, "x-oss-callback-var": cb_var_b64},
                        allowed_origins=self._allowed_test_origins,
                    )
                    put_headers["Content-Length"] = "0"
                    req_zero = urllib.request.Request(put_url, data=b"", headers=put_headers, method="PUT")
                    try:
                        with _urlopen_transfer(
                            req_zero, timeout=self.timeout_sec, opener=self._transfer_opener
                        ) as resp_zero:
                            cb_raw = resp_zero.read(65536)
                        cb_parsed = json.loads(cb_raw.decode("utf-8")) if cb_raw else None
                        cb_data = validate_115_api_envelope(cb_parsed, context="oss/callback")
                        if not isinstance(cb_data, dict):
                            raise CloudProviderError("provider_error", "115 OSS 回调未返回文件元数据对象")
                    except CloudProviderError:
                        raise
                    except Exception as exc:
                        raise _map_storage_http_error(exc, fallback_mapper=self._map_http_error) from exc
                    guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                    active_partials.discard(rel_posix)
                    done_zero_meta: dict[str, Any] = {
                        "size": 0,
                        "sha1": file_sha1,
                        "parentDirId": target_cid,
                        **_file_identity_fields(file_identity),
                    }
                    zero_fid = str(cb_data.get("file_id") or cb_data.get("fid") or "").strip()
                    if zero_fid:
                        done_zero_meta["remoteFileId"] = zero_fid
                    if not ledger_state.record_completed(
                        rel_posix,
                        done_zero_meta,
                    ):
                        return {"aborted": True, "offsetBytes": global_cursor}
                    guard.record_transfer_event(
                        path=rel_posix,
                        direction="upload",
                        status="transferred",
                        bytes_count=0,
                    )
                    continue

                if not upload_id:
                    init_mp_url, init_mp_headers = _build_oss_v1_url_and_headers(
                        endpoint=sts["endpoint"],
                        bucket=bucket,
                        object_key=object_key,
                        subresource="uploads",
                        method="POST",
                        access_key_id=sts["AccessKeyId"],
                        access_key_secret=sts["AccessKeySecret"],
                        security_token=sts["SecurityToken"],
                        allowed_origins=self._allowed_test_origins,
                    )
                    init_mp_headers["Content-Length"] = "0"
                    req_mp = urllib.request.Request(init_mp_url, data=b"", headers=init_mp_headers, method="POST")
                    try:
                        with _urlopen_transfer(
                            req_mp, timeout=self.timeout_sec, opener=self._transfer_opener
                        ) as resp_mp:
                            upload_id = _parse_oss_initiate_upload_id(resp_mp.read(65536))
                    except CloudProviderError:
                        raise
                    except Exception as exc:
                        raise _map_storage_http_error(exc, fallback_mapper=self._map_http_error) from exc
                    if not guard.save_upload_state(
                        sess_key,
                        {
                            "sha1": file_sha1,
                            "fileSize": file_size,
                            "targetCid": target_cid,
                            "pickCode": pick_code,
                            "bucket": bucket,
                            "object": object_key,
                            "uploadId": upload_id,
                            "partBytes": self.part_bytes,
                            "parts": {},
                        },
                        upload_state_factory=upload_state_factory,
                    ):
                        return {"aborted": True, "offsetBytes": global_cursor}
                    if rel_posix not in active_partials:
                        active_partials.add(rel_posix)
                        if not ledger_state.flush_header_if_changed():
                            return {"aborted": True, "offsetBytes": global_cursor}

                for part_num in range(1, num_parts + 1):
                    part_offset = (part_num - 1) * part_bytes
                    part_len = min(part_bytes, file_size - part_offset)
                    if part_num in completed_parts:
                        pct_skip = int((global_cursor + part_offset + part_len) * 100 // max(1, total_bytes))
                        if not progress_callback(min(99, pct_skip), global_cursor + part_offset + part_len, False):
                            return {"aborted": True, "offsetBytes": global_cursor + part_offset + part_len}
                        continue

                    pct_before = int((global_cursor + part_offset) * 100 // max(1, total_bytes))
                    if not progress_callback(min(99, pct_before), global_cursor + part_offset, False):
                        return {"aborted": True, "offsetBytes": global_cursor + part_offset}

                    subres = f"partNumber={part_num}&uploadId={urllib.parse.quote(upload_id, safe='')}"
                    part_url, part_headers = _build_oss_v1_url_and_headers(
                        endpoint=sts["endpoint"],
                        bucket=bucket,
                        object_key=object_key,
                        subresource=subres,
                        method="PUT",
                        access_key_id=sts["AccessKeyId"],
                        access_key_secret=sts["AccessKeySecret"],
                        security_token=sts["SecurityToken"],
                        content_type="application/octet-stream",
                        allowed_origins=self._allowed_test_origins,
                    )
                    part_headers["Content-Length"] = str(part_len)
                    try:
                        with _BoundedFileSliceReader(file_path, part_offset, part_len, guard, file_identity) as slice_reader:
                            part_req = urllib.request.Request(
                                part_url,
                                data=slice_reader,  # type: ignore[arg-type]
                                headers=part_headers,
                                method="PUT",
                            )
                            with _urlopen_transfer(
                                part_req, timeout=self.timeout_sec, opener=self._transfer_opener
                            ) as resp_part:
                                etag = str(resp_part.headers.get("ETag") or "").strip()
                                resp_part.read(4096)
                    except _TransferJobAborted:
                        raise
                    except Exception as exc:
                        mapped_part_exc = _map_storage_http_error(
                            exc,
                            fallback_mapper=self._map_http_error,
                            allow_not_found=resuming_multipart,
                        )
                        if resuming_multipart and mapped_part_exc.reason == "not_found":
                            guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                            active_partials.discard(rel_posix)
                            ledger_state.flush_header_if_changed()
                        raise mapped_part_exc from exc

                    if not etag:
                        raise CloudProviderError("provider_error", f"OSS 分片 {part_num} 响应缺少 ETag")
                    completed_parts[part_num] = etag
                    if not guard.save_upload_state(
                        sess_key,
                        {
                            "sha1": file_sha1,
                            "fileSize": file_size,
                            "targetCid": target_cid,
                            "pickCode": pick_code,
                            "bucket": bucket,
                            "object": object_key,
                            "uploadId": upload_id,
                            "partBytes": part_bytes,
                            "parts": {str(k): v for k, v in sorted(completed_parts.items())},
                        },
                        upload_state_factory=upload_state_factory,
                    ):
                        return {"aborted": True, "offsetBytes": global_cursor + part_offset}
                    done_in_file = part_offset + part_len
                    pct_after = int((global_cursor + done_in_file) * 100 // max(1, total_bytes))
                    if not progress_callback(min(99, pct_after), global_cursor + done_in_file, False):
                        return {"aborted": True, "offsetBytes": global_cursor + done_in_file}

                parts_xml = "".join(
                    f"<Part><PartNumber>{pn}</PartNumber><ETag>{_xml_escape(str(completed_parts[pn]))}</ETag></Part>"
                    for pn in range(1, num_parts + 1)
                )
                complete_xml = f"<CompleteMultipartUpload>{parts_xml}</CompleteMultipartUpload>".encode("utf-8")
                comp_url, comp_headers = _build_oss_v1_url_and_headers(
                    endpoint=sts["endpoint"],
                    bucket=bucket,
                    object_key=object_key,
                    subresource=f"uploadId={urllib.parse.quote(upload_id, safe='')}",
                    method="POST",
                    access_key_id=sts["AccessKeyId"],
                    access_key_secret=sts["AccessKeySecret"],
                    security_token=sts["SecurityToken"],
                    content_type="application/xml",
                    extra_oss_headers={"x-oss-callback": cb_b64, "x-oss-callback-var": cb_var_b64},
                    allowed_origins=self._allowed_test_origins,
                )
                comp_headers["Content-Length"] = str(len(complete_xml))
                comp_req = urllib.request.Request(comp_url, data=complete_xml, headers=comp_headers, method="POST")
                try:
                    with _urlopen_transfer(
                        comp_req, timeout=self.timeout_sec, opener=self._transfer_opener
                    ) as resp_comp:
                        cb_body = resp_comp.read(65536)
                    cb_json = json.loads(cb_body.decode("utf-8")) if cb_body else None
                    cb_data = validate_115_api_envelope(cb_json, context="oss/callback")
                    if not isinstance(cb_data, dict):
                        raise CloudProviderError("provider_error", "115 OSS 回调未返回文件元数据对象")
                except CloudProviderError:
                    raise
                except Exception as exc:
                    mapped_comp_exc = _map_storage_http_error(
                        exc,
                        fallback_mapper=self._map_http_error,
                        allow_not_found=resuming_multipart,
                    )
                    if resuming_multipart and mapped_comp_exc.reason == "not_found":
                        guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                        active_partials.discard(rel_posix)
                        ledger_state.flush_header_if_changed()
                    raise mapped_comp_exc from exc

                cb_fid = str(cb_data.get("file_id") or cb_data.get("fid") or "").strip()
                done_meta_115: dict[str, Any] = {
                    "size": file_size,
                    "sha1": file_sha1,
                    "parentDirId": target_cid,
                    **_file_identity_fields(file_identity),
                }
                if cb_fid:
                    done_meta_115["remoteFileId"] = cb_fid
                guard.clear_upload_state(sess_key, upload_state_factory=upload_state_factory)
                active_partials.discard(rel_posix)
                if not ledger_state.record_completed(rel_posix, done_meta_115):
                    return {"aborted": True, "offsetBytes": global_cursor}
                guard.record_transfer_event(
                    path=rel_posix,
                    direction="upload",
                    status="transferred",
                    bytes_count=file_size,
                )
                global_cursor += file_size

            if not ledger_state.flush():
                return {"aborted": True, "offsetBytes": total_bytes}
            if finalize_progress:
                if not progress_callback(100, total_bytes, False):
                    return {"aborted": True, "offsetBytes": total_bytes}
            if only_rel_paths is None:
                if not guard.save_committed_upload_manifest(
                    completed_files,
                    cloud_path=cloud_path,
                    target_root_id=target_root_id,
                    upload_state_factory=upload_state_factory,
                ):
                    return {"aborted": True, "offsetBytes": total_bytes}
        if only_rel_paths is None:
            guard.clear_transfer_ledger(upload_state_factory=upload_state_factory)
        if finalize_progress:
            progress_callback(100, total_bytes, True)
        return {"completed": True, "transferredBytes": total_bytes}
