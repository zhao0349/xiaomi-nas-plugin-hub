"""Offline library and renderer controls. All song information comes from Songloft on loopback."""
import socket
import threading
from pathlib import Path

from dlna import Controller, DlnaError
from local_player import LocalPlayer
from songloft_api import ApiError, field, number, play_mode, seek_position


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
        if path in ("playlists", "songs"):
            return self.api.library.get("/api/library/" + path, params)
        if path == "player":
            return self._player(field(params, "deviceId")).snapshot()
        raise ApiError("接口不存在", 404)

    def post(self, path, body):
        player = self._player(field(body, "deviceId"))
        if path == "player/play":
            playlist_id = self.api.library.playlist_id(number(body, "playlistId"))
            # Keep the playlist order and metadata as they were when the owner pressed Play.
            name, tracks = self.api.library.playback(playlist_id)
            for track in tracks:
                if track.get("is_video"):
                    track["media_mime"] = "audio/flac"
                elif Path(track["file_path"]).suffix.lower() in (".mp4", ".mov", ".m4a", ".m4b"):
                    track["media_mime"] = "audio/mp4"
            if not tracks:
                raise ApiError("该歌单没有可供局域网播放的本地歌曲")
            index = 0
            if body.get("songId") is not None:
                selected = number(body, "songId")
                index = next((i for i, song in enumerate(tracks) if song["id"] == selected), -1)
                if index < 0:
                    raise ApiError("选定的歌曲已不在此歌单中，请刷新后重试", 409)
            player.play(name, tracks, index, playlist_id=playlist_id, mode=play_mode(body) if "mode" in body else None)
        elif path == "player/toggle":
            player.toggle()
        elif path in ("player/next", "player/previous"):
            player.step(1 if path == "player/next" else -1)
        elif path == "player/mode":
            player.set_mode(play_mode(body))
        elif path == "player/seek":
            resume_position = player.seek(seek_position(body))
            if resume_position is not None:
                return {"seekPending": True, "position": resume_position}
        else:
            raise ApiError("接口不存在", 404)
        return {}

    def close(self):
        with self.players_lock:
            for player in self.players.values():
                player.close()
            self.players.clear()
