"""Map current Gallery/Recorder cloud listings into the production rebuild planner."""
from __future__ import annotations

import hashlib
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from audio_meta import backfill_mp3_id3v23_file, build_id3v23_tag, render_recorder_sidecar
from gallery import (PRIVATE_ALBUM_ID, apply_media_timestamp, backfill_gallery_jpeg, download_and_decrypt_item,
                     iter_all_items_batches, iter_shared_album_items, item_matches_media_filter, list_albums,
                     media_collision_name, safe_date_taken_ms)
from paths import (VALID_RECORDER_CATEGORIES, compute_recorder_rel_path, compute_target_rel_path,
                   drive_disambiguated_segment, drive_smb_name_key, is_drive_disambiguated_name,
                   sanitize_album_dir_name, sanitize_media_filename)
from rebuild import DirectStageSource, RebuildError
from rebuild_provider import snapshot_from_allocated_rows
from recorder import download_and_decrypt_recording, list_recordings_ex
from xmp import render_xmp_sidecar
from auth import MiCloudError


def _gallery_items(client, task, cancel, cursors, progress=None):
    albums = list_albums(client, strict_complete=True, cancel_event=cancel)
    names = {(a["albumId"], a["isShared"]): a["name"] for a in albums["albums"]}
    if albums["privateAlbum"]["present"]:
        names[PRIVATE_ALBUM_ID, False] = albums["privateAlbum"]["name"]
    personal = set(task.get("selectedAlbumIds") or ()) - {PRIVATE_ALBUM_ID}
    if task.get("includePrivateAlbum"):
        personal.add(PRIVATE_ALBUM_ID)
    selected = [(aid, False) for aid in sorted(personal)]
    selected += [(aid, True) for aid in sorted(set(task.get("selectedSharedAlbumIds") or ()))]
    seen = {}
    pages, count = 0, 0
    for aid, shared in selected:
        if (aid, shared) not in names:
            raise RebuildError("所选相册已不在当前云端列表，请重新选择", code="REBUILD_CHANGED")
        opts = dict(strict_complete=True, cancel_event=cancel)
        batches = (iter_shared_album_items(client, aid, **opts) if shared else
                   (rows for rows, _, _ in iter_all_items_batches(
                       client, album_id=aid, on_complete=lambda token: cursors.update({aid: token}), **opts)))
        # /allitems is a change feed from zero, not a list of distinct files.
        # In particular, a later page can delete an item on an earlier page.
        active = {}
        for rows in batches:
            pages += 1
            count += len(rows)
            if progress:
                progress(phase="scanning", scannedPages=pages, processed=count, totalItems=None, percent=None)
            for item in rows:
                iid = str(item.get("id") or item.get("sharedGalleryId") or "").strip()
                if not shared and item.get("status") not in (None, "custom"):
                    active.pop(iid, None)
                else:
                    active[iid] = item
        for iid, item in active.items():
            if not item_matches_media_filter(item, task.get("mediaFilter") or "all"):
                continue
            identity = (aid == PRIVATE_ALBUM_ID, item.get("sha1"), item.get("size"))
            if iid in seen:
                # The regular sync ledger is also keyed by item ID, not membership.
                if seen[iid] != identity or not identity[1]:
                    raise RebuildError("不同相册的同一媒体标识指向不同内容，未执行重建")
                continue
            seen[iid] = identity
            yield iid, item, aid, shared, names[aid, shared]


def _recordings(client, task, cancel, progress=None):
    selected = set(task.get("selectedCategories") or VALID_RECORDER_CATEGORIES)
    items, truncated = list_recordings_ex(client, cancel_event=cancel, strict_complete=True,
                                         on_page=(lambda pages, count: progress(phase="scanning", scannedPages=pages,
                                                   processed=count, totalItems=None, percent=None)) if progress else None)
    if truncated:
        raise RebuildError("录音列表超过分页上限，未执行重建", code="REBUILD_INCOMPLETE")
    for item in items:
        if item["category"] in selected:
            yield item["id"], item, item["category"], False, ""


class _MediaSource:
    def __init__(self, service, task, evidence, cancel, progress=None):
        self.service = service
        self.task = task
        self.recorder = task["taskType"] == "recorder"
        self.client = service._get_client(task["accountId"])
        self.items = {}
        self.album_names = {}
        self.side_suffix = (".json" if self.recorder and task.get("metadataSidecar") else
                            ".xmp" if not self.recorder and task.get("xmpSidecar") else "")
        cursors = {}
        listing = (_recordings(self.client, task, cancel, progress) if self.recorder else
                   _gallery_items(self.client, task, cancel, cursors, progress))
        rows = []
        old = {r["itemId"]: r for r in evidence}
        for iid, item, album, shared, album_name in listing:
            mime = str(item.get("mimeType") or "").lower()
            name = sanitize_media_filename(str(item.get("fileName") or ""), iid, mime)
            date = safe_date_taken_ms(item.get("recordedAtMs" if self.recorder else "dateTaken"))
            private = not self.recorder and album == PRIVATE_ALBUM_ID
            preset = task.get("dirPreset")
            if self.recorder:
                parts = compute_recorder_rel_path(preset or "category_ym", album, name, date)
            elif private:
                parts = (name,)
            else:
                parts = compute_target_rel_path(preset or "album_flat", sanitize_album_dir_name(album_name, album), name, date)
            typ = "audio" if self.recorder else ("video" if str(item.get("type")).lower() == "video" else "image")
            row = dict(itemId=iid, relPath="/".join(parts), sha1=item.get("sha1"), size=item.get("size"),
                       private=private, albumId=album, isShared=shared, mimeType=mime, mediaType=typ, dateTakenMs=date)
            if self.recorder and task.get("audioTagBackfillMp3") and name.lower().endswith(".mp3"):
                row["revision"] = hashlib.sha256(build_id3v23_tag(item)).hexdigest()
            self.album_names[album, shared] = album_name
            self.items[iid] = item
            rows.append(row)
        rows = self._allocate(rows, old)
        self.snapshot = snapshot_from_allocated_rows(rows, complete=True, gallery_cursors=cursors.items())

    def _allocate(self, rows, old):
        # Reserve old allocated paths first, including an explicitly retained cloud copy.
        # No disk reads here: an unrelated file at a desired path is a conflict
        # for the user to see, not a reason to silently rename the cloud file.
        occupied = set()

        def slots(row, path):
            suffix = self.side_suffix
            p = PurePosixPath(path)
            for n in (p.name, p.name + suffix) if suffix else (p.name,):
                yield row["private"], *(drive_smb_name_key(x) for x in (*p.parts[:-1], n))

        def previous(row):
            prior = old.get(row["itemId"])
            if not prior or prior.get("albumId") != row["albumId"] or bool(prior.get("private")) != row["private"]:
                return None
            path, desired = PurePosixPath(prior["relPath"]), PurePosixPath(row["relPath"])
            if path.parent != desired.parent:
                return None
            # A name kept for a collision isn't a permanent override for a cloud
            # rename. Reuse a recorded path only within this filename's family.
            if path.name == desired.name or is_drive_disambiguated_name(path.name, desired.name, row["itemId"]):
                return str(path)
            copy = re.search(r"(\.rebuild-[0-9a-f]{12}(?:-[0-9]+)?)", path.name)
            if copy and drive_disambiguated_segment(desired.name, copy[1], is_folder=False) == path.name:
                return str(path)
            return None

        for row in sorted(rows, key=lambda r: (previous(r) is None, r["itemId"])):
            path = PurePosixPath(row["relPath"])
            chosen = previous(row) or str(path)
            if any(k in occupied for k in slots(row, chosen)):
                for i in range(1000):
                    chosen = str(path.with_name(media_collision_name(path.name, row["itemId"], i)))
                    if not any(k in occupied for k in slots(row, chosen)):
                        break
                else:
                    raise RebuildError("同目录媒体重名过多，无法分配可读文件名")
            occupied.update(slots(row, chosen))
            row["relPath"] = chosen
            yield row
            if self.side_suffix:
                suffix = self.side_suffix
                data = self._sidecar(row["itemId"], row)
                side_id = "sidecar:" + row["itemId"]
                if side_id in self.items:
                    raise RebuildError("云端标识与元数据附件标识冲突")
                yield {**row, "itemId": side_id, "relPath": chosen + suffix, "ledger": False, "generated": True,
                       "anchor": row["itemId"], "suffix": suffix, "size": len(data),
                       "sha1": hashlib.sha1(data).hexdigest()}

    def _sidecar(self, primary, metadata):
        item = self.items[primary]
        if self.recorder:
            return render_recorder_sidecar(item)
        return render_xmp_sidecar(item, album_name=self.album_names[metadata["albumId"], metadata["isShared"]])

    def failure_payload(self, entry, metadata):
        item = self.items.get(entry.item_id)
        return dict(item) if item is not None else None

    def stage_download(self, entry, *, metadata, cancel):
        if entry.item_id not in self.items:
            return None
        return DirectStageSource(lambda staged_path: self._download_to_staging(entry, staged_path, metadata, cancel))

    def _download_to_staging(self, entry, staged_path: Path, metadata, cancel) -> tuple[int, str] | None:
        sandbox = self.service.sandbox
        kwargs = dict(
            sandbox=sandbox,
            dest_dir=staged_path.parent,
            final_filename=staged_path.name,
            force_target_path=staged_path,
            repair_mode="overwrite",
            speed_limit_kbps=int(self.task.get("speedLimitKBps") or 0),
            cancel_event=cancel,
            resume_enabled=False,
        )
        account = self.task["accountId"]
        item = self.items[entry.item_id]
        if self.recorder:
            result = download_and_decrypt_recording(
                self.client, item, micloud_keys=self.service._micloud_key_map(account), **kwargs,
            )
        else:
            result = download_and_decrypt_item(
                self.client, item, is_shared=metadata["isShared"],
                gallery_keys=self.service._gallery_key_map(account), **kwargs,
            )
        if isinstance(result, dict):
            if result.get("status") != "downloaded" or ("path" in result and Path(result["path"]) != staged_path):
                raise RebuildError("staged media download did not write expected target")
            return int(result["fileSize"]), str(result["sha1"]).lower()
        return None

    def fetch(self, entry, *, metadata, cancel):
        if entry.item_id not in self.items:
            return self._sidecar(metadata["anchor"], metadata)
        return self._open_download(entry, metadata, cancel)

    @contextmanager
    def _open_download(self, entry, metadata, cancel):
        # Reuse the sync downloader's block verification, speed limit and streamed
        # decryption. Never use system /tmp or the destination as scratch space.
        sandbox = self.service.sandbox
        base = sandbox.ensure_pool_staging_dir("micloudbackup/rebuild")
        with tempfile.TemporaryDirectory(prefix="media-", dir=base) as tmp:
            kwargs = dict(sandbox=sandbox, dest_dir=Path(tmp), final_filename="raw",
                          speed_limit_kbps=int(self.task.get("speedLimitKBps") or 0),
                          cancel_event=cancel, resume_enabled=False)
            account = self.task["accountId"]
            item = self.items[entry.item_id]
            if self.recorder:
                result = download_and_decrypt_recording(self.client, item, micloud_keys=self.service._micloud_key_map(account), **kwargs)
            else:
                result = download_and_decrypt_item(self.client, item, is_shared=metadata["isShared"],
                                                   gallery_keys=self.service._gallery_key_map(account), **kwargs)
            with result["path"].open("rb") as stream:
                yield stream

    def prepare(self, entry, path, *, metadata, cancel) -> bool:
        modified = False
        if entry.item_id in self.items:
            if self.recorder and self.task.get("audioTagBackfillMp3") and entry.rel_path.lower().endswith(".mp3"):
                modified, _, _ = backfill_mp3_id3v23_file(path, path.parent, self.items[entry.item_id])
            elif not self.recorder and self.task.get("exifBackfillJpeg"):
                modified, _, _ = backfill_gallery_jpeg(path, entry.rel_path, metadata["mimeType"], metadata["dateTakenMs"], entry.size)
        apply_media_timestamp(path, metadata["dateTakenMs"])
        return bool(modified)


def build_source(service, task, *, drive_segments, evidence, cancel, progress=None):
    return _MediaSource(service, task, evidence, cancel, progress)

def repair_sidecar_payload(client, task, primary, expected, recorder_items, album_names, cache, requested_ids, cancel):
    """Repair only the recorded sidecar bytes for the confirmed cloud version."""
    iid = primary["itemId"]
    if task["taskType"] == "recorder":
        candidates = [(recorder_items.get(iid), "")]
    else:
        if primary.get("albumId"):
            albums = [(primary["albumId"], bool(primary["isShared"]))]
        elif primary["relPath"].startswith("/"):
            # A deliberately retained primary has no synced row. Restrict lookup to its selected privacy scope.
            albums = [(PRIVATE_ALBUM_ID, False)] if task.get("includePrivateAlbum") else []
        else:
            albums = [(a, False) for a in task.get("selectedAlbumIds", ()) if a != PRIVATE_ALBUM_ID]
            albums.extend((a, True) for a in task.get("selectedSharedAlbumIds", ()))
        candidates = []
        for aid, shared in albums:
            key = aid, shared
            if key not in cache:
                batches = (iter_shared_album_items(client, aid, strict_complete=True, cancel_event=cancel) if shared else
                           (rows for rows, _, _ in iter_all_items_batches(client, album_id=aid, strict_complete=True,
                                                                          cancel_event=cancel)))
                found = {}
                for batch in batches:
                    for row in batch:
                        rid = str(row.get("id") or row.get("sharedGalleryId") or "")
                        if rid in requested_ids:
                            if shared or row.get("status") in (None, "custom"):
                                found[rid] = row
                            else:
                                found.pop(rid, None)
                cache[key] = found
            candidates.append((cache[key].get(iid), album_names.get(aid, "")))
    for item, name in candidates:
        if item and primary.get("sha1") and str(item.get("sha1") or "").lower() == primary["sha1"]:
            data = render_recorder_sidecar(item) if task["taskType"] == "recorder" else render_xmp_sidecar(item, album_name=name)
            if hashlib.sha1(data).hexdigest() == expected:
                return data
    raise MiCloudError("REBUILD_METADATA_CHANGED", "云端未返回与已核验版本一致的伴随文件，请重新同步。", 409)
