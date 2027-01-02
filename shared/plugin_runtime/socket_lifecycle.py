"""Shared Unix socket preparation, SIGTERM shutdown, and request origin guards."""

from __future__ import annotations

import contextlib
import os
import re
import socketserver
import signal
import stat
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    import grp
except ImportError:  # pragma: no cover - Windows
    grp = None  # type: ignore[assignment]

from .private_io import NON_ADMIN_ROLES, account_in_admin_users

ORIGIN_SCHEME_RE = re.compile(r'^[a-z][a-z0-9+.-]*$')

def resolve_socket_gid(socket_group: str | int | None) -> int | None:
    if socket_group is None:
        return None
    if isinstance(socket_group, int):
        return socket_group
    group_str = str(socket_group).strip()
    if not group_str:
        return None
    if group_str.isdigit():
        return int(group_str)
    if grp is None:
        raise RuntimeError(f"POSIX group resolution is unavailable for {group_str!r}")
    try:
        return grp.getgrnam(group_str).gr_gid
    except KeyError as exc:
        raise KeyError(f"Unknown socket group: {group_str!r}") from exc


def prepare_unix_socket_path(
    socket_path: str | Path,
    socket_group: str | int | None = None,
    default_dedicated_socket: str | Path | None = None,
    *,
    manage_existing_dir: bool = True,
) -> Path:
    sock_file = Path(socket_path)
    sock_dir = sock_file.parent
    gid = resolve_socket_gid(socket_group)
    is_private_socket = isinstance(socket_group, str) and not socket_group.strip()
    dir_mode = 0o700 if is_private_socket else 0o750

    try:
        st = os.lstat(sock_file)
    except FileNotFoundError:
        st = None
    if st is not None and not stat.S_ISSOCK(st.st_mode):
        raise FileExistsError(f"Refusing to remove existing non-socket path: {sock_file}")

    missing_dirs: list[Path] = []
    curr = sock_dir
    while not curr.exists() and not curr.is_symlink():
        missing_dirs.append(curr)
        if curr.parent == curr:
            break
        curr = curr.parent

    if missing_dirs:
        for new_dir in reversed(missing_dirs):
            new_dir.mkdir(mode=dir_mode, exist_ok=False)
            if gid is not None and hasattr(os, "chown"):
                os.chown(new_dir, -1, gid)
            try:
                os.chmod(new_dir, dir_mode)
            except OSError:
                pass
    else:
        try:
            dir_st = os.lstat(sock_dir)
        except OSError as exc:
            raise NotADirectoryError(f"Socket parent is not a directory: {sock_dir}") from exc
        if stat.S_ISLNK(dir_st.st_mode) or not stat.S_ISDIR(dir_st.st_mode):
            raise NotADirectoryError(f"Socket parent is not a directory: {sock_dir}")
        runtime_dir_env = os.environ.get("RUNTIME_DIRECTORY", "").strip()
        dedicated_dirs: set[Path] = set()
        if default_dedicated_socket is not None:
            dedicated_dirs.add(Path(default_dedicated_socket).parent)
        if runtime_dir_env:
            dedicated_dirs.update(Path(p) for p in runtime_dir_env.split(":") if p)
        if manage_existing_dir and sock_dir in dedicated_dirs:
            if gid is not None and hasattr(os, "chown"):
                os.chown(sock_dir, -1, gid)
            try:
                os.chmod(sock_dir, dir_mode)
            except OSError:
                pass

    if st is not None:
        sock_file.unlink()
    return sock_file


def _split_dn_tokens(dn: str) -> list[str]:
    tokens: list[str] = []
    buf: list[str] = []
    in_quote = False
    escaped = False
    for ch in dn:
        if escaped:
            buf.append("\\")
            buf.append(ch)
            escaped = False
            continue
        if ch == "\\":
            escaped = True
            continue
        if ch == '"':
            in_quote = not in_quote
            buf.append(ch)
            continue
        if not in_quote and ch in (",", "/", ";", "+"):
            tok = "".join(buf).strip()
            if tok:
                tokens.append(tok)
            buf.clear()
            continue
        buf.append(ch)
    if escaped:
        buf.append("\\")
    tok = "".join(buf).strip()
    if tok:
        tokens.append(tok)
    return tokens


def _unescape_dn_value(raw_val: str) -> str:
    val = raw_val.strip()
    if len(val) >= 2 and val.startswith('"') and val.endswith('"'):
        val = val[1:-1].strip()
    out: list[str] = []
    idx = 0
    n = len(val)
    while idx < n:
        ch = val[idx]
        if ch == "\\" and idx + 1 < n:
            nxt = val[idx + 1]
            if idx + 2 < n and nxt in "0123456789abcdefABCDEF" and val[idx + 2] in "0123456789abcdefABCDEF":
                byte_val = int(val[idx + 1 : idx + 3], 16)
                if 0x20 <= byte_val < 0x7F:
                    out.append(chr(byte_val))
                    idx += 3
                    continue
            out.append(nxt)
            idx += 2
            continue
        out.append(ch)
        idx += 1
    return "".join(out).strip()


def is_authorized_admin_dn(
    dn: str,
    user_id: str,
    admin_users: set[str] | None = None,
) -> bool:
    uid_num = user_id[1:] if user_id.startswith("u") else user_id
    if not uid_num:
        return False
    norm_user = user_id if user_id.startswith("u") else f"u{uid_num}"
    if admin_users is not None and not account_in_admin_users(norm_user, admin_users):
        return False
    cns: list[str] = []
    for tok in _split_dn_tokens(dn):
        if "=" not in tok:
            continue
        raw_k, raw_v = tok.split("=", 1)
        attr = raw_k.strip().upper()
        val = _unescape_dn_value(raw_v)
        if attr in ("OU", "ROLE"):
            if val.lower() in NON_ADMIN_ROLES:
                return False
        elif attr == "CN":
            cns.append(val)
    if not cns:
        return False
    valid_exact = {
        norm_user,
        uid_num,
        f"nas.{uid_num}",
        f"nas.{norm_user}",
        f"admin.{uid_num}",
        f"admin.{norm_user}",
    }
    valid_prefixes = (
        f"nas.{uid_num}.",
        f"nas.{norm_user}.",
        f"admin.{uid_num}.",
        f"admin.{norm_user}.",
    )
    return all(cn in valid_exact or cn.startswith(valid_prefixes) for cn in cns)


@contextlib.contextmanager
def sigterm_shutdown_context() -> Iterator[tuple[threading.Event, Callable[[Any | None], None], list[bool]]]:
    """Install a main-thread-only SIGTERM handler that wakes `serve_forever()` cleanly."""
    stop_requested = threading.Event()
    active_box: list[Any] = [None]
    dispatched_box: list[bool] = [False]
    installed = False
    prev_handler: Any = None

    def _register(srv: Any | None) -> None:
        if srv is None:
            active_box[0] = None
            return
        if stop_requested.is_set():
            return
        active_box[0] = srv
        if stop_requested.is_set() and not dispatched_box[0]:
            active_box[0] = None

    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
        def _on_sigterm(_signum: int, _frame: Any) -> None:
            stop_requested.set()
            srv_obj = active_box[0]
            if srv_obj is not None:
                active_box[0] = None
                dispatched_box[0] = True
                threading.Thread(
                    target=srv_obj.shutdown,
                    name="sigterm-shutdown",
                    daemon=True,
                ).start()

        prev_handler = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _on_sigterm)
        installed = True
    try:
        yield stop_requested, _register, dispatched_box
    finally:
        active_box[0] = None
        if installed:
            signal.signal(signal.SIGTERM, prev_handler)


def reject_overloaded_http_request(server: socketserver.BaseServer, request: Any) -> None:
    """Reject excess concurrent HTTP connections with 503 without spawning a new thread (0-swap RAM guard)."""
    body = (
        b'{"ok":false,"errorCode":"SERVER_BUSY",'
        b'"error":"\xe5\xb9\xb6\xe5\x8f\x91\xe8\xaf\xb7\xe6\xb1\x82\xe6\x95\xb0\xe5\xb7\xb2\xe8\xbe\xbe\xe7\xa1\xac\xe4\xbb\xb6\xe4\xbf\x9d\xe6\x8a\xa4\xe4\xb8\x8a\xe9\x99\x90\xef\xbc\x8c\xe8\xaf\xb7\xe7\xa8\x8d\xe5\x90\x8e\xe9\x87\x8d\xe8\xaf\x95"}\n'
    )
    resp = (
        b"HTTP/1.1 503 Service Unavailable\r\n"
        b"Content-Type: application/json; charset=utf-8\r\n"
        + f"Content-Length: {len(body)}\r\n".encode("ascii")
        + b"Cache-Control: no-store\r\n"
        b"Retry-After: 2\r\n"
        b"Connection: close\r\n\r\n"
        + body
    )
    try:
        request.settimeout(2.0)
        request.sendall(resp)
    except OSError:
        pass
    finally:
        server.shutdown_request(request)


def check_mutation_origin_headers(
    origin_vals: list[str],
    host_vals: list[str],
    sec_site: str,
    *,
    allow_app_host_origin: bool = False,
) -> bool:
    """Validate Origin/Host/Sec-Fetch-Site headers on mutating HTTP requests.

    On `lan_direct` / `lan_panel` (`allow_app_host_origin=False`), enforces strict
    same-origin web browser semantics. On `app_proxy` (`allow_app_host_origin=True`),
    additionally permits native desktop/mobile container host origins (empty, `null`,
    or non-http(s) scheme such as `file://`) while still rejecting third-party
    `http://` or `https://` web origins.
    """
    if len(origin_vals) > 1 or len(host_vals) > 1:
        return False
    raw_origin = origin_vals[0] if origin_vals else ""
    raw_host = host_vals[0] if host_vals else ""
    if any(
        ord(ch) < 32 or ord(ch) == 127
        for val in (raw_origin, raw_host, sec_site)
        for ch in val
    ):
        return False
    origin = raw_origin.strip()
    host = raw_host.strip()
    sec = sec_site.strip().lower()

    if not allow_app_host_origin:
        if sec and sec not in ("same-origin", "none"):
            return False
        if origin:
            if origin.lower() == "null":
                return False
            try:
                parsed_origin = urlparse(origin)
            except ValueError:
                return False
            if parsed_origin.scheme.lower() not in ("http", "https") or not parsed_origin.netloc:
                return False
            if not host or parsed_origin.netloc.lower() != host.lower():
                return False
        return True

    if origin and origin.lower() != "null":
        try:
            parsed_origin = urlparse(origin)
        except ValueError:
            return False
        scheme = (parsed_origin.scheme or "").lower()
        if scheme in ("http", "https"):
            if sec and sec not in ("same-origin", "none"):
                return False
            if not parsed_origin.netloc or not host or parsed_origin.netloc.lower() != host.lower():
                return False
            return True
        if not ORIGIN_SCHEME_RE.fullmatch(scheme) or not origin.lower().startswith(f"{scheme}://"):
            return False
        return (not sec) or (sec in ("same-origin", "none", "cross-site"))

    return (not sec) or (sec in ("same-origin", "none", "cross-site"))
