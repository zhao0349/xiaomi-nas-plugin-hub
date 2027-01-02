"""Offline library and renderer controls. All song information comes from Songloft on loopback."""
import socket
import threading
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path

from xmhub_songloft.dlna import Controller, DlnaError
from xmhub_songloft.local_player import LocalPlayer
from xmhub_songloft.songloft_api import ApiError, field, number, other_mode_conflict, play_mode, seek_position


class LocalMusic:
    def __init__(self, api):
        self.api = api
        self.controller = Controller()
        self.devices = []
        self.discovered = False
        self.discovery_lock = threading.Lock()
        self.players = {}
        self.players_lock = threading.Lock()
        self.start_locks = {}

    def start_lock(self, mac):
        if not mac:
            return nullcontext()
        with self.players_lock:
            return self.start_locks.setdefault(mac, threading.Lock())

    @contextmanager
    def hold_local_players(self, mac):
        # Never wait for a queue while holding the registry lock. Once held, the
        # monitor cannot issue another transport command until this handoff ends.
        with self.players_lock:
            players = [p for p in self.players.values() if mac and p.device.renderer_mac() == mac]
        with ExitStack() as locks:
            for player in players:
                locks.enter_context(player.lock)
            yield players

    def active_for_mac(self, mac):
        if not mac:
            return None
        with self.players_lock:
            players = [player for player in self.players.values() if player.device.renderer_mac() == mac]
        for player in players:
            snap = player.snapshot()
            if snap["state"] == "playing":
                song = snap.get("song") or {}
                return {
                    "mode": "local",
                    "state": "playing",
                    "songTitle": song.get("title") or "",
                    "deviceId": player.device.id,
                }
        return None

    def _cloud_active(self, mac):
        if not mac:
            return None
        try:
            data = self.api.miot("/player/active-by-mac", {"mac": mac}).get("data")
        except ApiError:
            return None
        if isinstance(data, dict) and data.get("active") is True and data.get("state") == "playing":
            return {
                "mode": "cloud",
                "state": "playing",
                "songTitle": data.get("songTitle") or "",
                "deviceId": data.get("deviceId") or "",
                "accountId": data.get("accountId") or "",
            }
        return None

    def _release_cloud(self, mac):
        if not mac:
            return
        try:
            self.api.miot("/player/release-to-dlna", {"mac": mac})
        except ApiError:
            pass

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
        # IDs bind both UDN and peer; a discovery label change must not reset
        # the queue when another renderer with the same UDN comes or goes.
        with self.players_lock:
            player = self.players.get(device.id)
            if player is None:
                player = self.players[device.id] = LocalPlayer(device, self._media_url)
        if player.device != device:
            with player._state_lock:
                player.device = device
        return player

    def get(self, path, params):
        if path == "devices":
            return self.discover(params.get("refresh") == "1")
        if path == "player":
            player = self._player(field(params, "deviceId"))
            snap = player.snapshot()
            other = None
            if snap["state"] != "playing":
                mac = player.device.renderer_mac()
                if mac:
                    other = self._cloud_active(mac)
            snap["otherPlayback"] = other
            return snap
        raise ApiError("接口不存在", 404)

    def post(self, path, body):
        player = self._player(field(body, "deviceId"))
        confirm = body.get("confirmTakeover") is True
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
            mode = play_mode(body) if "mode" in body else None
            def execute():
                player.play(name, tracks, index, playlist_id=playlist_id, mode=mode)
                return {}
            takes_over = True
        elif path == "player/toggle":
            takes_over = player.snapshot()["state"] == "paused"
            execute = lambda: (player.toggle(), {})[1]
        elif path in ("player/next", "player/previous"):
            if player.snapshot()["state"] not in ("playing", "paused"):
                player.step(1 if path == "player/next" else -1)
                return {}
            direction = 1 if path == "player/next" else -1
            takes_over = True
            execute = lambda: (player.step(direction), {})[1]
        elif path == "player/mode":
            player.set_mode(play_mode(body))
            return {}
        elif path == "player/seek":
            position = seek_position(body)
            if player.snapshot()["state"] != "playing":
                resume_position = player.seek(position)
                if resume_position is not None:
                    return {"seekPending": True, "position": resume_position}
                return {}
            takes_over = True
            def execute():
                resume_position = player.seek(position)
                if resume_position is not None:
                    return {"seekPending": True, "position": resume_position}
                return {}
        else:
            raise ApiError("接口不存在", 404)

        if not takes_over:
            return execute()

        mac = player.device.renderer_mac()
        with self.start_lock(mac):
            if mac and not confirm:
                other = self._cloud_active(mac)
                if other:
                    other_mode_conflict(other)
            result = execute()
            if result.get("seekPending") is True:
                return result
            if mac:
                self._release_cloud(mac)
        if not mac:
            resolved = player.device.renderer_mac()
            if resolved:
                with self.start_lock(resolved):
                    self._release_cloud(resolved)
        return result

    def close(self):
        with self.players_lock:
            for player in self.players.values():
                player.close()
            self.players.clear()
