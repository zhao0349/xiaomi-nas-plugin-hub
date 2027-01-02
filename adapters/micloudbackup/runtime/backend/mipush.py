"""Pure-stdlib Xiaomi MiPush v7 TLS client and gallery realtime push manager.

Connects to Xiaomi's official push gateway (app.chat.xiaomi.net) using the
reverse-engineered MiPush v7 binary framing, XIAOMI-PASS authentication, and
XML watermark/ACK protocol. Strictly zero third-party dependencies.
"""

from __future__ import annotations

import copy
import logging
import random
import secrets
import socket
import ssl
import string
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from typing import Any

try:
    from hub import log_utils as _mcb_log_utils
except ImportError:  # pragma: no cover - isolated tests
    _mcb_log_utils = None  # type: ignore[assignment]

from mipush_protocol import (
    ALLOWED_MIPUSH_PORTS,
    CONTACT_WATERMARK_NAME,
    DEFAULT_DEBOUNCE_MAX_WAIT_SEC,
    DEFAULT_DEBOUNCE_SEC,
    DEFAULT_PING_INTERVAL_SEC,
    DEFAULT_PONG_TIMEOUT_SEC,
    DRIVE_WATERMARK_NAME,
    FRAME_READ_TIMEOUT_SEC,
    GALLERY_WATERMARK_NAME,
    MAX_BACKOFF_SEC,
    MAX_PACKET_LEN,
    MAX_XML_BYTES,
    MIPUSH_AUTH_METHOD,
    MIPUSH_CHID,
    MIPUSH_CLIENT_VERSION,
    MIPUSH_DEFAULT_HOST,
    MIPUSH_DEFAULT_PORT,
    MIPUSH_GSLB_URL,
    MIPUSH_HEADER_LEN,
    MIPUSH_MAGIC,
    MIPUSH_PACKET_TYPE,
    MIPUSH_SDK_VERSION,
    MIPUSH_VERSION,
    NOTE_WATERMARK_NAME,
    SMS_WATERMARK_NAME,
    SOCKET_IDLE_POLL_SEC,
    TASK_TYPE_WATERMARKS,
    TODO_WATERMARK_NAME,
    WATERMARK_TO_TASK_TYPES,
    _DEFAULT_UA,
    _NoRedirectHandler,
    _encode_varint,
    _iter_pb_fields,
    _parse_and_validate_endpoint,
    _pb_bytes,
    _pb_str,
    _pb_varint,
    _read_varint,
    _recv_exact,
    _strip_ns,
    compute_cbind_sig,
    decode_client_header,
    decode_conn_bind_resp,
    decode_kick,
    decode_packet_v7_bytes,
    encode_client_header,
    encode_packet_v7,
    encode_ping_packet,
    encode_xm_msg_conn_bind,
    parse_gslb_endpoints_payload,
    parse_watermark_xml_and_build_ack,
    parse_watermarks_xml_and_build_ack,
    read_packet_v7,
    resolve_mipush_endpoints,
)


class MiPushAccountListener:
    """Single daemon-thread MiPush v7 listener bound to one Xiaomi account."""

    def __init__(
        self,
        *,
        account_id: str,
        user_id: str,
        device_id: str,
        token_getter: Callable[[], str],
        renew_fn: Callable[[], dict[str, Any]],
        on_gallery_change: Callable[[str], None] | None = None,
        on_auth_expired: Callable[[str], None],
        on_watermark_change: Callable[[str, frozenset[str]], None] | None = None,
        watched_watermarks: Iterable[str] | None = None,
        ping_interval_sec: float = DEFAULT_PING_INTERVAL_SEC,
        pong_timeout_sec: float = DEFAULT_PONG_TIMEOUT_SEC,
        endpoint_resolver: Callable[[], list[tuple[str, int]]] = resolve_mipush_endpoints,
        logger: logging.Logger | None = None,
    ) -> None:
        self.account_id = account_id
        self.user_id = str(user_id)
        try:
            self._uuid_int = int(self.user_id)
        except ValueError as exc:
            raise ValueError("user_id must be an integer") from exc
        if self._uuid_int < 0:
            raise ValueError("user_id must be non-negative")
        self.device_id = str(device_id)
        self._token_getter = token_getter
        self._renew_fn = renew_fn
        self._on_gallery_change = on_gallery_change
        self._on_watermark_change = on_watermark_change
        self._on_auth_expired = on_auth_expired
        self._watched_watermarks: frozenset[str] = (
            frozenset(str(w).strip() for w in watched_watermarks if str(w).strip())
            if watched_watermarks is not None
            else frozenset(WATERMARK_TO_TASK_TYPES.keys())
        )
        self.ping_interval_sec = max(10.0, float(ping_interval_sec))
        self.pong_timeout_sec = max(5.0, float(pong_timeout_sec))
        self._endpoint_resolver = endpoint_resolver
        self._logger = logger

        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._sock_lock = threading.Lock()
        self._active_sock: socket.socket | None = None

        self._status = "connecting"
        self._last_event_at: int | None = None
        self._last_watermark: str | None = None
        self._last_watermarks: dict[str, str] = {}
        self._seq = 0
        self._rand5 = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(5))
        self._udid = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))
        self._thread: threading.Thread | None = None

    def _log(self, level: int, event: str, **fields: Any) -> None:
        if self._logger is None:
            return
        if _mcb_log_utils is not None:
            _mcb_log_utils.log_event(self._logger, level, event, account_id=self.account_id, **fields)

    def _set_status(self, status: str) -> None:
        with self._state_lock:
            self._status = status

    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            return {
                "status": self._status,
                "lastEventAt": self._last_event_at,
            }

    def is_alive(self) -> bool:
        with self._state_lock:
            t = self._thread
        return t is not None and t.is_alive()

    def _safe_on_gallery_change(self) -> None:
        if self._on_gallery_change is None:
            return
        try:
            self._on_gallery_change(self.account_id)
        except Exception as exc:
            self._log(logging.WARNING, "mipush_gallery_callback_error", exc_type=type(exc).__name__)

    def _safe_on_watermark_change(self, changed: frozenset[str]) -> None:
        if self._on_watermark_change is None:
            if GALLERY_WATERMARK_NAME in changed:
                self._safe_on_gallery_change()
            return
        try:
            self._on_watermark_change(self.account_id, changed)
        except Exception as exc:
            self._log(logging.WARNING, "mipush_watermark_callback_error", exc_type=type(exc).__name__)

    def _safe_on_auth_expired(self) -> None:
        try:
            self._on_auth_expired(self.account_id)
        except Exception as exc:
            self._log(logging.WARNING, "mipush_auth_expired_callback_error", exc_type=type(exc).__name__)

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None:
                return
            t = threading.Thread(
                target=self._run,
                daemon=True,
                name=f"mcb-mipush-{self.account_id[:8]}",
            )
            self._thread = t
            t.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        with self._sock_lock:
            sock = self._active_sock
            self._active_sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        with self._state_lock:
            t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=timeout)

    def _next_pkt_id(self) -> str:
        self._seq += 1
        return f"{self._rand5}_{self._seq}"

    def _send_frame(self, sock: socket.socket, raw: bytes) -> None:
        sock.sendall(raw)

    def _send_cbind(self, sock: socket.socket, token: str) -> None:
        pkt_id = self._next_pkt_id()
        hdr = encode_client_header(
            chid=MIPUSH_CHID,
            uuid_int=self._uuid_int,
            resource=self.device_id,
            cmd="CBIND",
            pkt_id=pkt_id,
        )
        sig = compute_cbind_sig(
            user_id=self.user_id,
            device_id=self.device_id,
            pkt_id=pkt_id,
            service_token=token,
            chid=MIPUSH_CHID,
        )
        payload = encode_xm_msg_conn_bind(token=token, sig=sig, udid=self._udid)
        self._send_frame(sock, encode_packet_v7(hdr, payload))

    def _send_secmsg(self, sock: socket.socket, xml_bytes: bytes) -> None:
        pkt_id = self._next_pkt_id()
        hdr = encode_client_header(
            chid=MIPUSH_CHID,
            uuid_int=self._uuid_int,
            resource=self.device_id,
            cmd="SECMSG",
            pkt_id=pkt_id,
        )
        self._send_frame(sock, encode_packet_v7(hdr, xml_bytes))

    def _open_tls(self, endpoints: list[tuple[str, int]]) -> ssl.SSLSocket:
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        candidates = list(endpoints)
        random.shuffle(candidates)
        last_exc: Exception | None = None
        for host, port in candidates[:3]:
            if self._stop_event.is_set():
                raise ConnectionAbortedError("stopped")
            try:
                infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
            except OSError as exc:
                last_exc = exc
                continue
            for family, socktype, proto, _canon, sockaddr in infos:
                if self._stop_event.is_set():
                    raise ConnectionAbortedError("stopped")
                raw_sock: socket.socket | None = None
                tls_sock: ssl.SSLSocket | None = None
                try:
                    raw_sock = socket.socket(family, socktype, proto)
                    raw_sock.settimeout(10.0)
                    with self._sock_lock:
                        if self._stop_event.is_set():
                            try:
                                raw_sock.close()
                            except OSError:
                                pass
                            raise ConnectionAbortedError("stopped")
                        self._active_sock = raw_sock
                    raw_sock.connect(sockaddr)
                    tls_sock = ctx.wrap_socket(raw_sock, server_hostname=MIPUSH_DEFAULT_HOST)
                    tls_sock.settimeout(SOCKET_IDLE_POLL_SEC)
                    with self._sock_lock:
                        if self._stop_event.is_set():
                            self._active_sock = None
                            try:
                                tls_sock.close()
                            except OSError:
                                pass
                            raise ConnectionAbortedError("stopped")
                        self._active_sock = tls_sock
                    return tls_sock
                except ConnectionAbortedError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    sock_to_close = tls_sock if tls_sock is not None else raw_sock
                    with self._sock_lock:
                        if self._active_sock is raw_sock or (tls_sock is not None and self._active_sock is tls_sock):
                            self._active_sock = None
                    if sock_to_close is not None:
                        try:
                            sock_to_close.close()
                        except OSError:
                            pass
        raise RuntimeError(f"mipush_connect_failed:{type(last_exc).__name__ if last_exc else 'none'}")

    def set_watched_watermarks(self, watermarks: Iterable[str]) -> None:
        cleaned = frozenset(str(w).strip() for w in watermarks if str(w).strip())
        with self._state_lock:
            self._watched_watermarks = cleaned

    def _handle_watermarks(self, iq_type: str, watermarks: dict[str, str]) -> frozenset[str]:
        """Update in-memory watermark baselines and return the set of changed watched watermarks."""
        if not watermarks:
            return frozenset()
        changed: set[str] = set()
        now_ts = int(time.time())
        with self._state_lock:
            tracked_names = self._watched_watermarks | frozenset(WATERMARK_TO_TASK_TYPES.keys())
            for name, raw_val in watermarks.items():
                if name not in tracked_names:
                    continue
                val = str(raw_val or "").strip()
                if not val:
                    continue
                is_watched = name in self._watched_watermarks
                prev = self._last_watermarks.get(name)
                if name == GALLERY_WATERMARK_NAME and prev is None and self._last_watermark is not None:
                    prev = self._last_watermark
                if iq_type == "result":
                    if prev is None:
                        self._last_watermarks[name] = val
                        if name == GALLERY_WATERMARK_NAME:
                            self._last_watermark = val
                    elif prev != val:
                        self._last_watermarks[name] = val
                        if name == GALLERY_WATERMARK_NAME:
                            self._last_watermark = val
                        if is_watched:
                            self._last_event_at = now_ts
                            changed.add(name)
                elif iq_type == "set":
                    if prev != val:
                        self._last_watermarks[name] = val
                        if name == GALLERY_WATERMARK_NAME:
                            self._last_watermark = val
                        if is_watched:
                            self._last_event_at = now_ts
                            changed.add(name)
        return frozenset(changed)

    def _handle_gallery_watermark(self, iq_type: str, gallery_wm: str | None) -> bool:
        """Backward-compatible helper for gallery watermark baseline updates."""
        if not gallery_wm:
            return False
        return GALLERY_WATERMARK_NAME in self._handle_watermarks(iq_type, {GALLERY_WATERMARK_NAME: gallery_wm})

    def _run(self) -> None:
        backoff = 2.0
        while not self._stop_event.is_set():
            sock: ssl.SSLSocket | None = None
            token_retry = False
            try:
                self._set_status("connecting" if backoff <= 2.0 else "reconnecting")
                token = str(self._token_getter() or "")
                if not token:
                    res = self._renew_fn()
                    if res.get("ok"):
                        token = str(self._token_getter() or "")
                    elif res.get("kind") == "auth_expired":
                        self._set_status("auth_expired")
                        self._safe_on_auth_expired()
                        return
                    if not token:
                        self._set_status("reconnecting")
                        self._wait_backoff(backoff)
                        backoff = min(backoff * 2.0, MAX_BACKOFF_SEC)
                        continue

                if self._endpoint_resolver is resolve_mipush_endpoints:
                    endpoints = resolve_mipush_endpoints(logger=self._logger) or [
                        (MIPUSH_DEFAULT_HOST, MIPUSH_DEFAULT_PORT)
                    ]
                else:
                    endpoints = self._endpoint_resolver() or [(MIPUSH_DEFAULT_HOST, MIPUSH_DEFAULT_PORT)]
                sock = self._open_tls(endpoints)
                with self._sock_lock:
                    if self._stop_event.is_set():
                        return
                    if self._active_sock is None:
                        self._active_sock = sock

                self._send_cbind(sock, token)
                bound = False
                last_activity = time.monotonic()
                pending_ping_since: float | None = None
                cbind_deadline = time.monotonic() + 15.0

                while not self._stop_event.is_set():
                    kind, hdr_bytes, payload_bytes = read_packet_v7(sock, self._stop_event)
                    if kind == "stopped":
                        break
                    now = time.monotonic()
                    if not bound and now >= cbind_deadline:
                        raise TimeoutError("CBIND response timed out")
                    if pending_ping_since is not None and (now - pending_ping_since) >= self.pong_timeout_sec:
                        raise TimeoutError("MiPush PONG timed out")
                    if kind == "idle":
                        if bound and pending_ping_since is None and (now - last_activity) >= self.ping_interval_sec:
                            self._send_frame(sock, encode_ping_packet())
                            pending_ping_since = now
                        continue

                    if not hdr_bytes and not payload_bytes:
                        # Bare 16-byte heartbeat frame (empty header + empty payload).
                        last_activity = now
                        pending_ping_since = None
                        continue

                    try:
                        ch = decode_client_header(hdr_bytes)
                    except ValueError:
                        self._log(logging.WARNING, "mipush_malformed_protobuf", field="ClientHeader")
                        continue

                    last_activity = now
                    cmd = ch.get("cmd", "")
                    if not payload_bytes and cmd in ("", "PING"):
                        pending_ping_since = None
                        continue
                    if cmd == "PING":
                        # RP05 probe confirmed server replies cmd='PING' with a 2-byte payload.
                        pending_ping_since = None
                        continue
                    if cmd == "CBIND":
                        try:
                            resp = decode_conn_bind_resp(payload_bytes)
                        except ValueError:
                            self._log(logging.WARNING, "mipush_malformed_protobuf", field="XMMsgConnBindResp")
                            continue
                        err_code = int(ch.get("err_code") or 0)
                        err_t = str(resp.get("error_type") or "").strip()
                        err_r = str(resp.get("error_reason") or "").strip()
                        err_d = str(resp.get("error_desc") or "").strip()
                        if err_code == 0 and (resp["ok"] or (not err_t and not err_r and not err_d)):
                            bound = True
                            backoff = 2.0
                            pending_ping_since = None
                            self._set_status("connected")
                            self._log(logging.INFO, "mipush_bound")
                        else:
                            self._log(
                                logging.WARNING,
                                "mipush_cbind_error",
                                err_code=err_code,
                                error_type=err_t,
                                error_reason=err_r,
                            )
                            if (
                                err_t.lower() in ("token-expired", "invalid-token")
                                or err_r.lower() in ("token-expired", "invalid-token")
                            ):
                                token_retry = True
                            break
                    elif cmd == "KICK":
                        try:
                            kick = decode_kick(payload_bytes)
                        except ValueError:
                            self._log(logging.WARNING, "mipush_malformed_protobuf", field="XMMsgKick")
                            continue
                        kick_t = str(kick.get("type") or "").strip()
                        kick_r = str(kick.get("reason") or "").strip()
                        self._log(
                            logging.WARNING,
                            "mipush_kicked",
                            kick_type=kick_t,
                            kick_reason=kick_r,
                        )
                        if (
                            kick_t.lower() in ("token-expired", "invalid-token")
                            or kick_r.lower() in ("token-expired", "invalid-token")
                        ):
                            token_retry = True
                        break
                    elif cmd == "SECMSG":
                        try:
                            iq_type, watermarks, ack_bytes = parse_watermarks_xml_and_build_ack(payload_bytes)
                        except ValueError:
                            continue
                        except ET.ParseError:
                            continue
                        if ack_bytes is not None:
                            self._send_secmsg(sock, ack_bytes)
                        changed = self._handle_watermarks(iq_type, watermarks)
                        if changed:
                            self._safe_on_watermark_change(changed)

                if token_retry and not self._stop_event.is_set():
                    res = self._renew_fn()
                    if res.get("kind") == "auth_expired":
                        self._set_status("auth_expired")
                        self._safe_on_auth_expired()
                        return
                    self._set_status("reconnecting")
                    self._wait_backoff(backoff)
                    backoff = min(backoff * 2.0, MAX_BACKOFF_SEC)
                    continue
            except Exception as exc:
                if not self._stop_event.is_set():
                    self._set_status("reconnecting")
                    self._log(logging.WARNING, "mipush_disconnected", exc_type=type(exc).__name__)
            finally:
                close_sock = False
                with self._sock_lock:
                    if self._active_sock is sock:
                        self._active_sock = None
                        close_sock = True
                if close_sock and sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass

            if not self._stop_event.is_set():
                self._set_status("reconnecting")
                self._wait_backoff(backoff)
                backoff = min(backoff * 2.0, MAX_BACKOFF_SEC)

    def _wait_backoff(self, base_sec: float) -> None:
        jitter = random.uniform(0.0, min(5.0, base_sec * 0.2))
        self._stop_event.wait(base_sec + jitter)


class RealtimePushManager:
    """Manages on-demand per-account MiPush listeners with trailing-edge debounce."""

    def __init__(
        self,
        *,
        on_trigger: Callable[[str], None] | None = None,
        on_auth_expired: Callable[[str, int], None],
        on_watermark_trigger: Callable[[str, frozenset[str]], None] | None = None,
        debounce_sec: float = DEFAULT_DEBOUNCE_SEC,
        max_wait_sec: float = DEFAULT_DEBOUNCE_MAX_WAIT_SEC,
        listener_factory: Callable[..., Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._on_trigger = on_trigger
        self._on_watermark_trigger = on_watermark_trigger
        self._on_auth_expired = on_auth_expired
        self.debounce_sec = max(0.01, float(debounce_sec))
        self.max_wait_sec = max(self.debounce_sec, float(max_wait_sec))
        self._listener_factory = listener_factory
        self._logger = logger

        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._timers: dict[str, threading.Timer] = {}
        self._first_event_mono: dict[str, float] = {}
        self._timer_gens: dict[str, int] = {}
        self._pending_watermarks: dict[str, set[str]] = {}
        self._closed = False

    def _create_listener(self, account_id: str, spec: dict[str, Any], token: object) -> Any:
        kwargs: dict[str, Any] = {
            "account_id": account_id,
            "user_id": str(spec["user_id"]),
            "device_id": str(spec["device_id"]),
            "token_getter": spec["token_getter"],
            "renew_fn": spec["renew_fn"],
            "on_gallery_change": lambda aid: self.notify_event(
                aid, token, watermarks=frozenset({GALLERY_WATERMARK_NAME})
            ),
            "on_auth_expired": lambda aid: self._handle_auth_expired(aid, token),
            "logger": self._logger,
        }
        if self._listener_factory is not None:
            return self._listener_factory(**kwargs)
        kwargs["on_watermark_change"] = lambda aid, wms: self.notify_event(aid, token, watermarks=wms)
        if spec.get("watched_watermarks") is not None:
            kwargs["watched_watermarks"] = spec["watched_watermarks"]
        return MiPushAccountListener(**kwargs)

    def _handle_auth_expired(self, account_id: str, token: object) -> None:
        with self._lock:
            entry = self._entries.get(account_id)
            if self._closed or entry is None or entry["token"] is not token:
                return
            session_gen = int(entry["session_gen"])
            timer = self._timers.pop(account_id, None)
            self._first_event_mono.pop(account_id, None)
            self._pending_watermarks.pop(account_id, None)
            self._timer_gens[account_id] = self._timer_gens.get(account_id, 0) + 1
        if timer is not None:
            timer.cancel()
        try:
            self._on_auth_expired(account_id, session_gen)
        except Exception as exc:
            if self._logger is not None and _mcb_log_utils is not None:
                _mcb_log_utils.log_event(
                    self._logger,
                    logging.WARNING,
                    "mipush_auth_expired_callback_error",
                    account_id=account_id,
                    exc_type=type(exc).__name__,
                )

    def notify_event(
        self,
        account_id: str,
        token: object | None = None,
        *,
        watermarks: Iterable[str] | None = None,
    ) -> None:
        """Coalesce burst watermark events with a trailing-edge debounce capped by max_wait_sec."""
        old_timer: threading.Timer | None = None
        incoming = (
            {str(w).strip() for w in watermarks if str(w).strip()}
            if watermarks is not None
            else {GALLERY_WATERMARK_NAME}
        )
        if not incoming:
            return
        with self._lock:
            entry = self._entries.get(account_id)
            if self._closed or entry is None or (token is not None and entry["token"] is not token):
                return
            self._pending_watermarks.setdefault(account_id, set()).update(incoming)
            now = time.monotonic()
            first = self._first_event_mono.get(account_id)
            if first is None:
                first = now
                self._first_event_mono[account_id] = first
            elapsed = max(0.0, now - first)
            delay = min(self.debounce_sec, max(0.01, self.max_wait_sec - elapsed))
            old_timer = self._timers.pop(account_id, None)
            gen = self._timer_gens.get(account_id, 0) + 1
            self._timer_gens[account_id] = gen
            timer = threading.Timer(delay, self._fire_debounced, args=(account_id, gen))
            timer.daemon = True
            self._timers[account_id] = timer
            timer.start()
        if old_timer is not None:
            old_timer.cancel()

    def _fire_debounced(self, account_id: str, gen: int) -> None:
        with self._lock:
            if self._closed or self._timer_gens.get(account_id) != gen:
                return
            self._timers.pop(account_id, None)
            self._first_event_mono.pop(account_id, None)
            changed = frozenset(self._pending_watermarks.pop(account_id, set())) or frozenset(
                {GALLERY_WATERMARK_NAME}
            )
            if account_id not in self._entries:
                return
        try:
            if self._on_watermark_trigger is not None:
                self._on_watermark_trigger(account_id, changed)
            elif self._on_trigger is not None:
                self._on_trigger(account_id)
        except Exception as exc:
            if self._logger is not None and _mcb_log_utils is not None:
                _mcb_log_utils.log_event(
                    self._logger,
                    logging.WARNING,
                    "mipush_trigger_callback_error",
                    account_id=account_id,
                    exc_type=type(exc).__name__,
                )

    def reconcile(self, desired_accounts: dict[str, dict[str, Any]]) -> None:
        """Ensure active listeners match desired_accounts. Stops listeners outside lock."""
        to_stop: list[Any] = []
        timers_to_cancel: list[threading.Timer] = []

        with self._lock:
            if self._closed:
                return
            # Stop removed listeners
            for aid in list(self._entries.keys()):
                if aid not in desired_accounts:
                    entry = self._entries.pop(aid)
                    to_stop.append(entry["listener"])
                    t = self._timers.pop(aid, None)
                    self._first_event_mono.pop(aid, None)
                    self._pending_watermarks.pop(aid, None)
                    self._timer_gens[aid] = self._timer_gens.get(aid, 0) + 1
                    if t is not None:
                        timers_to_cancel.append(t)

            # Start missing or stale-generation listeners
            for aid, spec in desired_accounts.items():
                want_gen = int(spec.get("session_gen") or 0)
                existing = self._entries.get(aid)
                if existing is not None:
                    listener = existing["listener"]
                    snap_status = str((listener.snapshot() or {}).get("status") or "")
                    same_gen = int(existing["session_gen"]) == want_gen
                    alive = bool(listener.is_alive())
                    if same_gen and (alive or snap_status == "auth_expired"):
                        if spec.get("watched_watermarks") is not None and hasattr(
                            listener, "set_watched_watermarks"
                        ):
                            listener.set_watched_watermarks(spec["watched_watermarks"])
                        continue
                    to_stop.append(listener)
                    self._entries.pop(aid, None)
                    t = self._timers.pop(aid, None)
                    self._first_event_mono.pop(aid, None)
                    self._pending_watermarks.pop(aid, None)
                    self._timer_gens[aid] = self._timer_gens.get(aid, 0) + 1
                    if t is not None:
                        timers_to_cancel.append(t)
                token = object()
                new_listener = self._create_listener(aid, spec, token)
                try:
                    new_listener.start()
                except Exception as exc:
                    if self._logger is not None and _mcb_log_utils is not None:
                        _mcb_log_utils.log_event(
                            self._logger,
                            logging.WARNING,
                            "mipush_listener_start_error",
                            account_id=aid,
                            exc_type=type(exc).__name__,
                        )
                    continue
                self._entries[aid] = {"listener": new_listener, "session_gen": want_gen, "token": token}

        for t in timers_to_cancel:
            t.cancel()
        for listener in to_stop:
            try:
                listener.stop()
            except Exception:
                pass

    def status_for(self, account_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._entries.get(account_id)
            listener = entry["listener"] if entry is not None else None
        if listener is None:
            return {"status": "disabled", "lastEventAt": None}
        snap = listener.snapshot() or {}
        return {
            "status": str(snap.get("status") or "disabled"),
            "lastEventAt": snap.get("lastEventAt"),
        }

    def close(self, timeout: float | None = None) -> None:
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            self._closed = True
            timers = list(self._timers.values())
            self._timers.clear()
            self._first_event_mono.clear()
            self._pending_watermarks.clear()
            listeners = [e["listener"] for e in self._entries.values()]
            self._entries.clear()
        for t in timers:
            t.cancel()
        for listener in listeners:
            try:
                if deadline is None:
                    listener.stop()
                else:
                    listener.stop(timeout=min(3.0, max(0.0, deadline - time.monotonic())))
            except Exception:
                pass
