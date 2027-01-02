"""Owner-authenticated source, playlist and scanner operations for Songloft."""
import threading
import time

from xmhub_songloft.songloft_api import ApiError, number


PREFIX = "/api/library/"
SCAN_ACTIVE = {"scanning", "importing", "splitting_cue", "creating_playlists", "cancelling"}


class Library:
    def __init__(self, api):
        self.api = api
        self.lock = threading.RLock()
        self._migration_lock = threading.Lock()
        self._config_lock = threading.Lock()
        self._migrated = False
        self._migration_generation = 0
        self.pending_scan = False

    def reset_migration(self):
        with self.lock:
            self._migrated = False
            self._migration_generation += 1

    def _ensure_migrated(self):
        with self.lock:
            if self._migrated:
                return None
        with self._migration_lock:
            with self.lock:
                if self._migrated:
                    return None
                gen = self._migration_generation
            current = self.api.call("/settings/music-path")
            if current.get("hub_sources") is None:
                old = current.get("path") or ""
                root = self.api.sandbox.default_logical_root
                # Fresh upstream instances use the relative path 'music'.
                migrated = [old] if old == root or old.startswith(root + "/") else []
                current.update(hub_sources=migrated, hub_include_video=False)
                self.api.call("/settings/music-path", method="PUT", data=current)
            with self.lock:
                if self._migration_generation == gen:
                    self._migrated = True
            return current

    def _config(self):
        migrated = self._ensure_migrated()
        if migrated is not None:
            return migrated
        return self.api.call("/settings/music-path")

    def sources(self):
        cfg = self._config()
        return {"sources": cfg["hub_sources"], "includeVideo": bool(cfg.get("hub_include_video"))}

    def _store(self, route, data):
        self._ensure_migrated()  # Migrate the previous single root before the first transaction.
        request = {**data, "route": route}
        for key in ("playlistId", "songId", "beforeId", "afterId", "limit", "offset"):
            if key in request:
                request[key] = number(request, key)
                if not -(2**63) <= request[key] < 2**63:
                    raise ApiError("数字参数超出范围")
        if "songIds" in request:
            ids = request["songIds"]
            if not isinstance(ids, list) or any(type(i) is not int or not 0 < i < 2**63 for i in ids):
                raise ApiError("歌曲 ID 列表无效")
        reply = self.api.call("/hub/library", method="POST", data=request)
        if "error" in reply:
            raise ApiError(reply["error"], reply["status"])
        return reply["result"]

    def playlist_id(self, pid, song_id=None):
        selection = {"playlistId": pid}
        if song_id is not None:
            if song_id <= 0:
                raise ApiError("选中的歌曲已不在此歌单，请刷新后重试", 409)
            selection["songId"] = song_id
        return self._store("id", selection)

    def playback(self, pid):
        return self._store("playback", {"playlistId": pid})

    def get(self, path, query):
        route = path.removeprefix(PREFIX)
        if route == "sources":
            return self.sources()
        if route == "scan/progress":
            result = self.api.call("/scan/progress")
            result["local_song_count"] = self._store("count", {})
            return {k: result.get(k) for k in ("status", "total_files", "scanned_files", "failed_files", "local_song_count")}
        if route in {"playlists", "songs"}:
            return self._store(route, query)
        raise ApiError("接口不存在", 404)

    def _scan(self):
        cfg = self.sources()
        if not cfg["sources"]:
            return {}
        for source in cfg["sources"]:
            self.api.sandbox.require_existing_host_dir(source)
        self.api.call("/scan", method="POST", data={})
        return {}

    def _rescan_when_idle(self):
        try:
            while self.api.call("/scan/progress").get("status") in SCAN_ACTIVE:
                time.sleep(1)
        except ApiError:
            with self.lock:
                self.pending_scan = False
            return  # The owner stopped the engine.
        with self.lock:
            self.pending_scan = False
        try:
            self._scan()
        except ApiError as exc:
            if exc.status == 409:
                self._queue_rescan()

    def _queue_rescan(self):
        with self.lock:
            if not self.pending_scan:
                self.pending_scan = True
                threading.Thread(target=self._rescan_when_idle, daemon=True).start()

    def _sources_post(self, data):
        roots = data.get("sources")
        if not isinstance(roots, list) or not isinstance(data.get("includeVideo"), bool):
            raise ApiError("请提交音乐源目录列表和视频开关")
        with self._config_lock:
            roots = list(dict.fromkeys(self.api.sandbox.require_existing_host_dir(p)[0] for p in roots))
            cfg = self._config()
            cfg.update(hub_sources=roots, hub_include_video=data["includeVideo"],
                       path=roots[0] if roots else "music")
            self.api.call("/settings/music-path", method="PUT", data=cfg)
            # Update already indexed playlists before a new scan finishes.
            self._store("count", {})
            try:
                self._scan()
            except ApiError as exc:
                if exc.status != 409:
                    raise
                self._queue_rescan()
            return {"sources": roots, "includeVideo": data["includeVideo"]}

    def post(self, path, data):
        route = path.removeprefix(PREFIX)
        if route == "sources":
            return self._sources_post(data)
        if route == "scan":
            return self._scan()
        if route in {"playlists/create", "playlists/delete", "playlists/rename", "songs/add", "songs/remove", "songs/move"}:
            return self._store(route, data)
        raise ApiError("接口不存在", 404)
