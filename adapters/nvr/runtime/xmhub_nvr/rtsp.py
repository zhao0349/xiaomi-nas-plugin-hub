"""RTSP URL validation, SSRF host checks, and ffprobe stream probing."""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
from fractions import Fraction
import ipaddress
import json
import socket
import subprocess
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from hub.security import SecurityBoundaryError

FFPROBE = "/usr/bin/ffprobe"
PROTOCOLS = "pipe,rtsp,rtp,tcp,udp,tls,crypto"
CODECS = {"h264": "h264", "hevc": "h265"}


def _invalid(message):
    return SecurityBoundaryError("INVALID_INPUT", message, 400)



def _text(value, limit):
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise _invalid("字段含有无效字符或超长")
    return value


def _bool(value):
    if type(value) is not bool:
        raise _invalid("开关值必须为布尔值")
    return value


def _int(value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise _invalid(f"数值应为 {minimum} 至 {maximum} 范围内的整数")
    return value


def _authority(host, port):
    host = f"[{host}]" if ":" in host else host
    return host if port is None else f"{host}:{port}"


def _rtsp_port(parts):
    return parts.port or (322 if parts.scheme == "rtsps" else 554)


def _split_rtsp(raw):
    raw = _text(raw, 4096)
    try:
        parsed = urlsplit(raw)
        if (parsed.scheme not in ("rtsp", "rtsps") or not parsed.hostname
                or parsed.fragment or "\\" in raw or any(c.isspace() for c in raw)
                or "%" in parsed.hostname or parsed.port == 0):
            raise ValueError
    except ValueError:
        raise _invalid("请输入有效的 RTSP 或 RTSPS 流地址") from None
    return parsed


def _resolved_host(host, port):
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(row[4][0]) for row in
                         socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
        except (OSError, ValueError, UnicodeError):
            raise _invalid("摄像头主机名解析失败") from None
    for addr in addresses:
        ip = getattr(addr, "ipv4_mapped", None) or addr
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or str(ip) == "255.255.255.255":
            raise SecurityBoundaryError("RTSP_HOST_DENIED", "禁止连接回环、链路本地或非单播地址")
    if not addresses:
        raise _invalid("摄像头主机名无可用地址")
    return str(addresses[0])


def _stream_fields(payload, prefix, previous, *, probe=False):
    key = prefix + "Url"
    raw = payload.get(key, previous.get("url", ""))
    if raw == "" and prefix == "sub":
        return {}
    parts = _split_rtsp(raw)
    _resolved_host(parts.hostname, _rtsp_port(parts))
    authority = _authority(parts.hostname, parts.port)
    url = urlunsplit((parts.scheme, authority, parts.path, parts.query, ""))
    prior = urlsplit(previous.get("url", ""))
    same_host = (prior.scheme == parts.scheme and prior.hostname == parts.hostname
                 and _rtsp_port(prior) == _rtsp_port(parts))
    keep_key = "keep" + prefix.title() + "Password"
    keep = _bool(payload.get(keep_key, probe or key not in payload))
    username = payload.get(prefix + "Username", unquote(parts.username) if parts.username is not None else
                           previous.get("username", "") if same_host else "")
    password = payload.get(prefix + "Password", unquote(parts.password) if parts.password is not None else
                           previous.get("password", "") if same_host and keep else "")
    if keep and same_host and not password:
        password = previous.get("password", "")
    if password and not username:
        raise _invalid("摄像头密码需要对应的用户名")
    return {"url": url, "username": _text(username, 256), "password": _text(password, 1024)}


def _connect_url(stream, *, userinfo):
    parts = _split_rtsp(stream["url"])
    # Use this checked IP at dial time, including after a service restart.
    port = _rtsp_port(parts)
    authority = _authority(_resolved_host(parts.hostname, port), port)
    if userinfo and stream["username"]:
        authority = quote(stream["username"], safe="") + ":" + quote(stream["password"], safe="") + "@" + authority
    return urlunsplit((parts.scheme, authority, parts.path, parts.query, ""))


def _concat_input(stream):
    url = _connect_url(stream, userinfo=True).replace("'", "'\\''")
    return f"ffconcat version 1.0\nfile '{url}'\noption rtsp_transport tcp\n".encode()


def _probe_result(error=None):
    return {"available": False, "videoCodec": None, "width": None, "height": None, "fps": None,
            "audioCodec": None, "audioSampleRate": None, "audioChannels": None, "error": error}


def _probe(stream):
    result = _probe_result()
    if not stream:
        return result
    script = _concat_input(stream)
    try:
        response = subprocess.run(
            [FFPROBE, "-v", "error", "-protocol_whitelist", PROTOCOLS, "-f", "concat", "-safe", "0",
             "-i", "pipe:0", "-show_streams", "-of", "json"],
            input=script, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=12,
            shell=False, check=False,
        )
        if response.returncode:
            return _probe_result(f"ffprobe 退出码 {response.returncode}")
        tracks = json.loads(response.stdout)["streams"]
        video = next((row for row in tracks if row.get("codec_type") == "video"), {})
        if not video.get("codec_name") or not video.get("width"):
            return _probe_result("未探测到可用视频轨道")
        audio = next((row for row in tracks if row.get("codec_type") == "audio"), {})
        result.update(available=True, videoCodec=video["codec_name"], width=video["width"],
                      height=video.get("height"), audioCodec=audio.get("codec_name"),
                      audioChannels=audio.get("channels"))
        if audio.get("sample_rate"):
            result["audioSampleRate"] = int(audio["sample_rate"])
        for key in ("avg_frame_rate", "r_frame_rate"):
            with contextlib.suppress(ValueError, ZeroDivisionError):
                fps = float(Fraction(video.get(key) or "0"))
                if fps > 0:
                    result["fps"] = round(fps, 3)
                    break
        return result
    except FileNotFoundError:
        return _probe_result("未安装 /usr/bin/ffprobe")
    except subprocess.TimeoutExpired:
        return _probe_result("RTSP 探测超时")
    except (OSError, ValueError, KeyError):
        return _probe_result("无法读取媒体探测信息")


def _probe_pair(streams):
    main = _probe(streams["main"])
    sub = _probe(streams["sub"])
    error = main["error"] or sub["error"]
    if main["available"] and main["videoCodec"] not in CODECS:
        error = "主流视频编码不支持当前 MP4 录像与回放"
    return {"probedAt": datetime.now(timezone.utc).isoformat(), "main": main, "sub": sub,
            "error": error}


def _masked(stream):
    if not stream:
        return ""
    parts = urlsplit(stream["url"])
    # Some cameras embed a secret in a path segment as well as in the query.
    return urlunsplit((parts.scheme, parts.netloc, "/***", "", ""))
