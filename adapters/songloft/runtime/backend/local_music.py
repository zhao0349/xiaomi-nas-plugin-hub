"""Offline library and renderer controls. All song information comes from Songloft on loopback."""
import socket
import threading
from urllib.parse import urlencode

from dlna import Controller, DlnaError
from local_player import LocalPlayer
from songloft_api import ApiError, field, number, song_fields


ALL_LOCAL = 9007199254740991  # MIoT uses the same ID for its virtual library playlist.


class LocalMusic:
    def __init__(self, api):
        self.api = api
        self.controller = Controller()
        self.devices = []
        self.discovered = False
        self.discovery_lock = threading.Lock()
        self.players = {}
        self.players_lock = threading.Lock()

    def discover(self, refresh):
        with self.discovery_lock:
            if refresh or not self.discovered:
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
                        # Route selection is local and does not send a datagram.
                        route.connect(("239.255.255.250", 1900))
                        local_ip = route.getsockname()[0]
                    self.devices = self.controller.discover(local_ip)
                    self.discovered = True
                except OSError as exc:
                    raise DlnaError("未能通过 NAS 局域网接口发现音箱") from exc
            return {"devices": [{"id": device.id, "name": device.name} for device in self.devices]}

    def _page(self, route, params, offset, limit):
        return self.api.call(route + "?" + urlencode({**params, "limit": limit, "offset": offset}))

    def _rows(self, route, params, key):
        offset = 0
        while True:
            page = self._page(route, params, offset, 250)
            rows = page[key]
            yield from rows
            offset += len(rows)
            if not rows or offset >= page["total"]:
                return

    def playlists(self):
        count = self._page("/songs", self._all_params(""), 0, 1)["total"]
        lists = [{"id": ALL_LOCAL, "name": "全部本地歌曲", "count": count}]
        for row in self._rows("/playlists", {"type": "normal", "song_source": "local"}, "playlists"):
            lists.append({"id": row["id"], "name": row["name"], "count": row["song_count"] - row["remote_count"]})
        return {"playlists": lists}

    @staticmethod
    def _all_params(keyword):
        return {"type": "local", "keyword": keyword, "sort": "id", "order": "asc", "exclude_playlist_labels": "none"}

    def _source(self, playlist, keyword):
        if playlist == ALL_LOCAL:
            return "全部本地歌曲", "/songs", self._all_params(keyword)
        if playlist <= 0:
            raise ApiError("无效的本地歌单")
        info = self.api.call(f"/playlists/{playlist}")
        return info["name"], f"/playlists/{playlist}/songs", {
            "keyword": keyword, "sort": info.get("sort_by") or "position", "order": info.get("sort_order") or "asc",
        }

    def songs(self, params):
        playlist = number(params, "playlistId")
        offset = max(0, number(params, "offset", 0))
        _, route, options = self._source(playlist, params.get("q", ""))
        if playlist == ALL_LOCAL:
            page = self._page(route, options, offset, 50)
            return {"songs": [song_fields(s) for s in page["songs"]], "total": page["total"]}
        # Named playlists may mix local files and Internet tracks.
        result = []
        total = 0
        for row in self._rows(route, options, "songs"):
            if row["type"] == "local":
                if offset <= total < offset + 50:
                    result.append(song_fields(row))
                total += 1
        return {"songs": result, "total": total}

    def _media_url(self, device, song):
        # A stale or modified library record must not grant access outside this owner's pool.
        self.api.sandbox.normalize_logical_and_host_path(song["file_path"])
        base = f"http://{device.local_ip}:{self.api.port}"
        return self.api.engine.local_media_url(base, song["id"], device.peer)

    def _player(self, device_id):
        device = self.controller.get(device_id)
        with self.players_lock:
            player = self.players.get(device_id)
            if player is None or player.device != device:
                if player is not None:
                    player.close()
                self.players[device_id] = LocalPlayer(device, self._media_url)
            return self.players[device_id]

    def get(self, path, params):
        if path == "devices":
            return self.discover(params.get("refresh") == "1")
        if path == "playlists":
            return self.playlists()
        if path == "songs":
            return self.songs(params)
        if path == "player":
            return self._player(field(params, "deviceId")).snapshot()
        raise ApiError("接口不存在", 404)

    def post(self, path, body):
        player = self._player(field(body, "deviceId"))
        if path == "player/play":
            self.api.sandbox.require_existing_host_dir(self.api.call("/settings/music-path")["path"])
            name, route, params = self._source(number(body, "playlistId"), "")
            # Keep the playlist order and metadata as they were when the owner pressed Play.
            tracks = [{k: row[k] for k in ("id", "title", "artist", "file_path", "duration")}
                      for row in self._rows(route, params, "songs") if row["type"] == "local"]
            if not tracks:
                raise ApiError("该歌单没有可供局域网播放的本地歌曲")
            index = 0
            if body.get("songId") is not None:
                selected = number(body, "songId")
                index = next((i for i, song in enumerate(tracks) if song["id"] == selected), -1)
                if index < 0:
                    raise ApiError("选定的歌曲已不在此歌单中，请刷新后重试", 409)
            player.play(name, tracks, index)
        elif path == "player/toggle":
            player.toggle()
        elif path == "player/next":
            player.next()
        else:
            raise ApiError("接口不存在", 404)
        return {}

    def close(self):
        with self.players_lock:
            for player in self.players.values():
                player.close()
            self.players.clear()
