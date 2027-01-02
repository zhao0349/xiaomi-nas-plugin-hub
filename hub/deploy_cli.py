"""CLI argument parsing, owner/catalog resolution, and human output for hub.deploy."""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import log_utils
from .deploy_preflight import (
    HUB_BASE_POSIX,
    USER_ID_RE,
    DeployError,
    _normalize_user_id,
    _validate_root,
    detect_owner_user_ids,
)
from .signing import SignatureError, find_openssl


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hub.deploy",
        description="Xiaomi NAS Plugin Hub one-click deploy, preflight, trust-anchor, repair & uninstall tool",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser, *, allow_dry_run: bool = True) -> None:
        p.add_argument("--root", type=Path, default=Path("/"), help="Filesystem root for isolated testing")
        p.add_argument("--no-system", action="store_true", help="Skip systemctl/nginx/health commands")
        p.add_argument("--json", action="store_true", help="Emit stable machine-readable JSON output")
        if allow_dry_run:
            p.add_argument("--dry-run", action="store_true", help="Validate and preview plan without making changes")

    pre_p = sub.add_parser("preflight", help="Read-only environment & trust-anchor compatibility checks")
    pre_p.add_argument("--user-id", default=None, help="Optional NAS user ID to validate")
    add_common(pre_p, allow_dry_run=False)

    for cmd_name, cmd_help in (
        ("install", "Verify signed catalog, pin trust anchor, and install Hub"),
        ("upgrade", "Verify new signed catalog against pinned trust anchor and upgrade Hub"),
    ):
        cp = sub.add_parser(cmd_name, help=cmd_help)
        cp.add_argument("--user-id", default=None, help="NAS owner user ID (e.g. u10001; auto-detected if omitted)")
        cp.add_argument("--catalog", type=Path, default=None, help="Signed catalog directory path (defaults to ./catalog beside deploy.sh)")
        cp.add_argument("--trusted-public-key", type=Path, default=None, help="Out-of-band trusted PEM public key")
        cp.add_argument("--public-key-sha256", default=None, help="Out-of-band trusted DER public key SHA-256 hex digest")
        cp.add_argument("--trust-catalog-key", action="store_true", help="Explicitly trust repository-public.pem from your self-built catalog")
        cp.add_argument("--rotate-trust-anchor", action="store_true", help="Explicitly rotate pinned trust anchor")
        if cmd_name == "install":
            cp.add_argument(
                "--lan-password-stdin", action="store_true",
                help="Read the initial LAN password from one line of stdin for unattended setup",
            )
        add_common(cp)

    rep_p = sub.add_parser("repair", help="Verify installed catalog against pinned anchor and repair Hub/plugins")
    rep_p.add_argument("--user-id", default=None, help="NAS owner user ID (e.g. u10001; auto-detected if omitted)")
    add_common(rep_p)

    un_p = sub.add_parser("uninstall", help="Withdraw Hub native entry cleanly while preserving user data")
    un_p.add_argument("--user-id", default=None, help="NAS owner user ID (e.g. u10001; auto-detected if omitted)")
    un_p.add_argument("--clean-security", action="store_true", help="Also clear Hub security state & session signing key")
    un_p.add_argument("--remove-trust-anchor", action="store_true", help="Explicitly remove pinned trust anchor PEM")
    un_p.add_argument(
        "--uninstall-plugins",
        action="store_true",
        help="Also uninstall managed plugins safely (clean_mode=none, preserves configs & /nas/pool0)",
    )
    add_common(un_p)

    return parser


def _resolve_cli_user_id(
    root: Path,
    explicit_user_id: str | None,
    *,
    interactive: bool,
    as_json: bool,
    validate_root_fn: Callable[[Path], tuple[Path, bool]] = _validate_root,
) -> str:
    if explicit_user_id is not None:
        return _normalize_user_id(explicit_user_id)[0]
    resolved_root, _ = validate_root_fn(root)
    installed_uid, candidates = detect_owner_user_ids(resolved_root)
    if installed_uid is not None:
        if not as_json:
            print(f"已自动沿用已绑定机主账号：{installed_uid}", flush=True)
        return installed_uid
    if len(candidates) == 1:
        if not as_json:
            print(f"已自动识别机主账号：{candidates[0]}", flush=True)
        return candidates[0]
    if len(candidates) > 1:
        if not interactive:
            raise DeployError(
                "AMBIGUOUS_USER_ID",
                f"检测到多个 NAS 账号（{', '.join(candidates)}），请通过 --user-id 指定机主账号。",
                details={"candidates": candidates},
            )
        print("检测到多个 NAS 用户登记文件，请选择机主账号：", flush=True)
        for idx, uid in enumerate(candidates, start=1):
            pool_hint = "（存在数据池目录）" if (resolved_root / "nas" / "pool0" / uid / "data").is_dir() else ""
            print(f"  [{idx}] {uid}{pool_hint}", flush=True)
        while True:
            sys.stdout.write(f"请输入序号 [1-{len(candidates)}]（默认 1）：")
            sys.stdout.flush()
            try:
                raw = sys.stdin.readline()
            except KeyboardInterrupt as exc:
                raise DeployError("USER_ID_CANCELLED", "已取消操作。") from exc
            if raw == "":
                raise DeployError("USER_ID_CANCELLED", "未能读取账号选择，已取消操作。")
            choice = raw.strip() or "1"
            if choice.isdigit():
                num = int(choice)
                if 1 <= num <= len(candidates):
                    return candidates[num - 1]
            if USER_ID_RE.fullmatch(choice):
                norm = _normalize_user_id(choice)[0]
                if norm in candidates:
                    return norm
            print("输入无效，请输入列表中的序号或完整账号 ID。", file=sys.stderr, flush=True)

    if not interactive:
        raise DeployError(
            "USER_ID_REQUIRED",
            "未能自动探测到机主账号（未找到 /data/plugin/u*.list），请通过 --user-id 指定。",
        )
    print("未在 /data/plugin/ 下找到 u*.list 登记文件。", flush=True)
    while True:
        sys.stdout.write("请输入机主账号 ID（例如 u10001）：")
        sys.stdout.flush()
        try:
            raw = sys.stdin.readline()
        except KeyboardInterrupt as exc:
            raise DeployError("USER_ID_CANCELLED", "已取消操作。") from exc
        if raw == "":
            raise DeployError("USER_ID_CANCELLED", "未能读取机主账号，已取消操作。")
        try:
            return _normalize_user_id(raw)[0]
        except DeployError as exc:
            print(f"{exc}", file=sys.stderr, flush=True)


def _resolve_cli_catalog(explicit_catalog: Path | None, *, source_root: Path) -> Path:
    if explicit_catalog is not None:
        return explicit_catalog
    default_catalog = source_root / "catalog"
    manifest = default_catalog / "catalog.json"
    if (
        not default_catalog.is_symlink()
        and default_catalog.is_dir()
        and not manifest.is_symlink()
        and manifest.is_file()
    ):
        return default_catalog
    raise DeployError(
        "CATALOG_REQUIRED",
        "未指定 --catalog，且部署目录下未找到默认的 catalog/ 目录。",
    )



def _detect_lan_ipv4_addresses(*, subprocess_run: Any = subprocess.run) -> list[str]:
    ips: list[str] = []
    seen: set[str] = set()
    ip_bin = next((p for p in ("/usr/sbin/ip", "/sbin/ip", shutil.which("ip")) if p and Path(p).is_file()), None)
    if ip_bin:
        res = subprocess_run([ip_bin, "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 4:
                    iface = parts[1].rstrip(":")
                    if iface == "docker0" or iface.startswith(("veth", "br-")):
                        continue
                    ip_str = parts[3].split("/", 1)[0]
                    with contextlib.suppress(ValueError):
                        addr = ipaddress.ip_address(ip_str)
                        if not addr.is_loopback and not addr.is_link_local and ip_str not in seen:
                            seen.add(ip_str)
                            ips.append(ip_str)
    if not ips:
        for target in ("223.5.5.5", "1.1.1.1"):
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.connect((target, 80))
                candidate = sock.getsockname()[0]
                addr = ipaddress.ip_address(candidate)
                if not addr.is_loopback and not addr.is_link_local and candidate not in seen:
                    seen.add(candidate)
                    ips.append(candidate)
                    break
            except OSError:
                continue
            finally:
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.close()
    return ips


def _read_lan_cert_fingerprint(root_str: str | None, *, subprocess_run: Any = subprocess.run) -> str | None:
    if not root_str:
        return None
    cert_path = Path(root_str) / HUB_BASE_POSIX.lstrip("/") / "tls" / "lan-cert.pem"
    if cert_path.is_symlink() or not cert_path.is_file():
        return None
    try:
        openssl = find_openssl()
    except SignatureError:
        return None
    res = subprocess_run(
        [openssl, "x509", "-in", str(cert_path), "-noout", "-fingerprint", "-sha256"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return None
    line = (res.stdout or "").strip()
    return line.split("=", 1)[1].strip() if "=" in line else (line or None)


def _print_human(result: dict[str, Any], *, subprocess_run: Any = subprocess.run) -> None:
    if "checks" in result:
        print(f"Preflight ok={result['ok']} root={result['root']}")
        for item in result["checks"]:
            print(f"  [{item['status'].upper()}] {item['id']}: {item['summary']}")
        return
    print(f"[{result.get('action', 'deploy')}] ok={result.get('ok')} dryRun={result.get('dryRun', False)}")
    if "trustAnchor" in result:
        ta = result["trustAnchor"]
        print(f"  trustAnchor={ta.get('action')} sha256={ta.get('sha256')} source={ta.get('source')}")
    if "catalog" in result:
        print(f"  packages={result['catalog'].get('packageCount')}")
    if "lanPassword" in result:
        print("  局域网管理密码已设置。" if result["lanPassword"] == "configured" else "  已保留现有局域网管理密码。")
    if result.get("ok") and not result.get("dryRun") and result.get("action") in ("install", "upgrade", "repair"):
        lan_ips = [] if result.get("isolatedRoot") else _detect_lan_ipv4_addresses(subprocess_run=subprocess_run)
        if lan_ips:
            for ip_addr in lan_ips:
                print(f"  局域网管理面板：https://{ip_addr}:18443")
        else:
            print("  局域网管理面板：https://<NAS内网IP>:18443")
        cert_fp = _read_lan_cert_fingerprint(result.get("root"), subprocess_run=subprocess_run)
        if cert_fp:
            print(f"  本机 HTTPS 证书 SHA-256 指纹：{cert_fp}")
        print("  也可在小米智能存储客户端（登录机主账号）点击「社区插件市场」进入。")


def run_cli_main(argv: list[str] | None = None, *, deps: Any) -> int:
    os.umask(0o077)
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    try:
        if args.command == "preflight":
            result = deps.run_preflight(args.root, user_id=args.user_id)
            exit_code = 0 if result["ok"] else 1
        elif args.command == "install":
            user_id = _resolve_cli_user_id(
                args.root,
                args.user_id,
                interactive=sys.stdin.isatty() and not as_json,
                as_json=as_json,
                validate_root_fn=deps._validate_root,
            )
            catalog_dir = _resolve_cli_catalog(args.catalog, source_root=deps.native_entry.SOURCE)
            password_reader = None
            if args.lan_password_stdin or sys.stdin.isatty():
                password_reader = lambda: deps._read_install_password(from_stdin=args.lan_password_stdin)
            result = deps.deploy_install(
                user_id=user_id,
                catalog_dir=catalog_dir,
                root=args.root,
                execute_system=not args.no_system,
                trusted_public_key=args.trusted_public_key,
                public_key_sha256=args.public_key_sha256,
                trust_catalog_key=args.trust_catalog_key,
                rotate_trust_anchor=bool(args.rotate_trust_anchor),
                dry_run=bool(args.dry_run),
                initial_password_reader=password_reader,
            )
            exit_code = 0
        elif args.command == "upgrade":
            user_id = _resolve_cli_user_id(
                args.root,
                args.user_id,
                interactive=sys.stdin.isatty() and not as_json,
                as_json=as_json,
                validate_root_fn=deps._validate_root,
            )
            catalog_dir = _resolve_cli_catalog(args.catalog, source_root=deps.native_entry.SOURCE)
            result = deps.deploy_upgrade(
                user_id=user_id,
                catalog_dir=catalog_dir,
                root=args.root,
                execute_system=not args.no_system,
                trusted_public_key=args.trusted_public_key,
                public_key_sha256=args.public_key_sha256,
                trust_catalog_key=args.trust_catalog_key,
                rotate_trust_anchor=bool(args.rotate_trust_anchor),
                dry_run=bool(args.dry_run),
            )
            exit_code = 0
        elif args.command == "repair":
            user_id = _resolve_cli_user_id(
                args.root,
                args.user_id,
                interactive=sys.stdin.isatty() and not as_json,
                as_json=as_json,
                validate_root_fn=deps._validate_root,
            )
            result = deps.deploy_repair(
                user_id=user_id,
                root=args.root,
                execute_system=not args.no_system,
                dry_run=bool(args.dry_run),
            )
            exit_code = 0
        else:
            user_id = _resolve_cli_user_id(
                args.root,
                args.user_id,
                interactive=sys.stdin.isatty() and not as_json,
                as_json=as_json,
                validate_root_fn=deps._validate_root,
            )
            result = deps.deploy_uninstall(
                user_id=user_id,
                root=args.root,
                execute_system=not args.no_system,
                clean_security=bool(args.clean_security),
                remove_trust_anchor=bool(args.remove_trust_anchor),
                uninstall_plugins=bool(args.uninstall_plugins),
                dry_run=bool(args.dry_run),
            )
            exit_code = 0
    except DeployError as exc:
        if args.command != "preflight" and not bool(getattr(args, "dry_run", False)):
            try:
                err_logger = log_utils.configure_service_logger(
                    "hub-deploy",
                    root=args.root,
                    default_log_dir=deps.native_entry.hub_log_dir(args.root),
                    settings_path=deps.native_entry.hub_log_settings_path(args.root),
                )
                log_utils.log_event(
                    err_logger,
                    logging.ERROR,
                    "hub_deploy_cli_failed",
                    command=args.command,
                    error_code=exc.code,
                    error=str(exc),
                )
            except Exception:
                pass
        err_payload: dict[str, Any] = {"ok": False, "errorCode": exc.code, "error": str(exc)}
        if exc.details:
            err_payload["details"] = exc.details
        if as_json:
            print(json.dumps(err_payload, ensure_ascii=False))
        else:
            print(f"ERROR [{exc.code}]: {exc}", file=sys.stderr)
        return exc.exit_code
    except (*deps.CLI_HANDLED_ERRORS, SignatureError, OSError, ValueError, RuntimeError) as exc:
        if args.command != "preflight" and not bool(getattr(args, "dry_run", False)):
            try:
                err_logger = log_utils.configure_service_logger(
                    "hub-deploy",
                    root=args.root,
                    default_log_dir=deps.native_entry.hub_log_dir(args.root),
                    settings_path=deps.native_entry.hub_log_settings_path(args.root),
                )
                log_utils.log_event(
                    err_logger,
                    logging.ERROR,
                    "hub_deploy_cli_failed",
                    command=args.command,
                    exc_type=type(exc).__name__,
                    error=str(exc),
                )
            except Exception:
                pass
        err_payload = {"ok": False, "errorCode": "DEPLOY_ERROR", "error": str(exc)}
        if as_json:
            print(json.dumps(err_payload, ensure_ascii=False))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        _print_human(result, subprocess_run=deps.subprocess.run)
    return exit_code
