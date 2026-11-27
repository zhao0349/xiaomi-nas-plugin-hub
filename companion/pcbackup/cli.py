"""CLI entrypoint for Xiaomi NAS PC Backup Windows Companion (GUI default + automation subcommands)."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

from . import APP_DISPLAY_NAME, __version__
from .config import PairingBundleError
from .engine import CompanionController
from .logging_utils import redact_sensitive_text
from .paths import LocalPathSecurityError
from .tls_client import NasApiError, RedirectDisallowedError, TlsPinMismatchError


def _ensure_utf8_stdio() -> None:
    """Ensure stdout/stderr use UTF-8 on Windows frozen executables running without `-X utf8`."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _print_output(data: Any, *, as_json: bool) -> None:
    _ensure_utf8_stdio()
    if sys.stdout is None:
        return
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, (dict, list)):
                print(f"{k}: {json.dumps(v, ensure_ascii=False)}")
            else:
                print(f"{k}: {v}")
    else:
        print(data)


def build_parser() -> argparse.ArgumentParser:
    top_shared = argparse.ArgumentParser(add_help=False)
    top_shared.add_argument("--data-dir", type=Path, default=None, help="Override companion local data directory")
    top_shared.add_argument("--base-path-prefix", default=None, help="NAS plugin path prefix (default /apps/pcbackup)")
    top_shared.add_argument("--chunk-size-bytes", type=int, default=None, help="Override chunk size bytes")
    top_shared.add_argument("--batch-file-limit", type=int, default=None, help="Override files per batch")

    sub_shared = argparse.ArgumentParser(add_help=False)
    sub_shared.add_argument("--data-dir", type=Path, default=argparse.SUPPRESS, help="Override companion local data directory")
    sub_shared.add_argument("--base-path-prefix", default=argparse.SUPPRESS, help="NAS plugin path prefix (default /apps/pcbackup)")
    sub_shared.add_argument("--chunk-size-bytes", type=int, default=argparse.SUPPRESS, help="Override chunk size bytes")
    sub_shared.add_argument("--batch-file-limit", type=int, default=argparse.SUPPRESS, help="Override files per batch")

    parser = argparse.ArgumentParser(
        prog="xiaomi-pcbackup-companion",
        description=f"{APP_DISPLAY_NAME} v{__version__} CLI/GUI",
        parents=[top_shared],
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command")

    p_gui = sub.add_parser("gui", parents=[sub_shared], help="Launch desktop 4-panel GUI with tray")
    p_gui.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    p_smoke = sub.add_parser("gui-smoke", parents=[sub_shared], help="Non-blocking GUI construction & mutex smoke check")
    p_smoke.add_argument("--hold-sec", type=float, default=0.0)
    p_smoke.add_argument("--smoke-output", type=Path, default=None)
    p_smoke.add_argument("--json", action="store_true")

    p_pair = sub.add_parser("pair", parents=[sub_shared], help="Pair with NAS via XMHUB-PAIR-V1 bundle")
    g_pair = p_pair.add_mutually_exclusive_group(required=True)
    g_pair.add_argument("--bundle", help="XMHUB-PAIR-V1:... string")
    g_pair.add_argument("--bundle-file", type=Path, help="Read pairing bundle from file")
    p_pair.add_argument("--device-name", default=None, help="Custom PC display name")
    p_pair.add_argument("--json", action="store_true")

    p_unpair = sub.add_parser("unpair", parents=[sub_shared], help="Clear local pairing & DPAPI token")
    p_unpair.add_argument("--json", action="store_true")

    p_auth_dir = sub.add_parser("authorize-dir", parents=[sub_shared], help="Authorize a local directory for backup")
    p_auth_dir.add_argument("--path", required=True, help="Local directory absolute path")
    p_auth_dir.add_argument("--label", default=None, help="Friendly display label")
    p_auth_dir.add_argument("--json", action="store_true")

    p_rev_dir = sub.add_parser("revoke-dir", parents=[sub_shared], help="Revoke authorization for a local directory")
    p_rev_dir.add_argument("--source-id", required=True)
    p_rev_dir.add_argument("--json", action="store_true")

    p_list_dir = sub.add_parser("list-dirs", parents=[sub_shared], help="List locally authorized directories")
    p_list_dir.add_argument("--json", action="store_true")

    p_status = sub.add_parser("status", parents=[sub_shared], help="Show companion connection, sources, and jobs")
    p_status.add_argument("--refresh", action="store_true", help="Send heartbeat and refresh jobs from NAS")
    p_status.add_argument("--json", action="store_true")

    p_sync = sub.add_parser("sync", parents=[sub_shared], help="Run incremental backup sync")
    p_sync.add_argument("--job-id", default=None, help="Sync only this jobId")
    p_sync.add_argument("--full-verify", action="store_true", help="Re-hash all files ignoring cache")
    p_sync.add_argument("--once", action="store_true", help="Run a single sync pass and exit (default)")
    p_sync.add_argument("--force", action="store_true", help="Run even if schedule interval is not yet due")
    p_sync.add_argument("--json", action="store_true")

    p_daemon = sub.add_parser("daemon", parents=[sub_shared], help="Run background scheduler loop in foreground")
    p_daemon.add_argument("--poll-sec", type=int, default=20)

    p_pause = sub.add_parser("pause", parents=[sub_shared], help="Pause a job locally on this PC")
    p_pause.add_argument("--job-id", required=True)
    p_pause.add_argument("--json", action="store_true")

    p_resume = sub.add_parser("resume", parents=[sub_shared], help="Resume a locally paused job")
    p_resume.add_argument("--job-id", required=True)
    p_resume.add_argument("--json", action="store_true")

    p_auto = sub.add_parser("autostart", parents=[sub_shared], help="Inspect or toggle Windows HKCU Run autostart")
    g_auto = p_auto.add_mutually_exclusive_group(required=True)
    g_auto.add_argument("--enable", action="store_true")
    g_auto.add_argument("--disable", action="store_true")
    g_auto.add_argument("--status", action="store_true")
    p_auto.add_argument("--json", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(raw_argv)

    cmd = args.command or "gui"
    as_json = bool(getattr(args, "json", False))

    ctrl = CompanionController(
        data_dir=args.data_dir,
        base_path_prefix=args.base_path_prefix or "/apps/pcbackup",
        chunk_size_bytes=args.chunk_size_bytes,
        batch_file_limit=args.batch_file_limit,
    )

    try:
        if cmd == "gui":
            from .gui import launch_gui

            return launch_gui(ctrl)

        if cmd == "gui-smoke":
            from .gui import run_gui_smoke

            res = run_gui_smoke(ctrl, hold_sec=args.hold_sec, smoke_output=args.smoke_output)
            _print_output(res, as_json=as_json)
            return 0 if res.get("ok") else 1

        if cmd == "pair":
            bundle_str = (
                args.bundle
                if args.bundle is not None
                else Path(args.bundle_file).read_text(encoding="utf-8").strip()
            )
            snap = ctrl.pair_with_bundle(bundle_str, device_name=args.device_name)
            _print_output(
                {
                    "ok": True,
                    "deviceId": snap["deviceId"],
                    "deviceName": snap["deviceName"],
                    "nasUrl": snap["nasUrl"],
                    "certSha256": snap["certSha256"],
                    "connectionState": snap["connectionState"],
                },
                as_json=as_json,
            )
            return 0

        if cmd == "unpair":
            snap = ctrl.unpair()
            _print_output({"ok": True, "connectionState": snap["connectionState"]}, as_json=as_json)
            return 0

        if cmd == "authorize-dir":
            src = ctrl.authorize_directory(args.path, label=args.label)
            _print_output({"ok": True, "source": src}, as_json=as_json)
            return 0

        if cmd == "revoke-dir":
            src = ctrl.revoke_directory(args.source_id)
            _print_output({"ok": True, "source": src}, as_json=as_json)
            return 0

        if cmd == "list-dirs":
            snap = ctrl.get_snapshot()
            _print_output({"ok": True, "authorizedSources": snap["authorizedSources"]}, as_json=as_json)
            return 0

        if cmd == "status":
            if args.refresh:
                ctrl.refresh_from_nas()
            _print_output(ctrl.get_snapshot(), as_json=as_json)
            return 0

        if cmd == "sync":
            force = bool(args.force or args.once or args.job_id or args.full_verify)
            outcomes = ctrl.run_sync_cycle(
                target_job_id=args.job_id,
                full_verify=bool(args.full_verify),
                force=force,
            )
            failed = [o for o in outcomes if o.get("phase") == "failed"]
            payload = {"ok": len(failed) == 0, "outcomes": outcomes, "snapshot": ctrl.get_snapshot()}
            _print_output(payload, as_json=as_json)
            return 0 if not failed else 1

        if cmd == "pause":
            ctrl.set_local_paused(args.job_id, True)
            _print_output({"ok": True, "jobId": args.job_id, "localPaused": True}, as_json=as_json)
            return 0

        if cmd == "resume":
            ctrl.set_local_paused(args.job_id, False)
            _print_output({"ok": True, "jobId": args.job_id, "localPaused": False}, as_json=as_json)
            return 0

        if cmd == "autostart":
            if args.status:
                res = ctrl.get_snapshot()["autostart"]
            else:
                res = ctrl.set_autostart(bool(args.enable))
            _print_output({"ok": True, "autostart": res}, as_json=as_json)
            return 0

        if cmd == "daemon":
            ctrl.start_background()
            stop_requested = ctrl._stop_event

            def _handle_sig(_signum: int, _frame: Any) -> None:
                stop_requested.set()
                ctrl._wake_event.set()

            for sig_name in ("SIGINT", "SIGTERM"):
                sig = getattr(signal, sig_name, None)
                if sig is not None:
                    try:
                        signal.signal(sig, _handle_sig)
                    except (OSError, ValueError):
                        pass

            poll_sec = max(5, int(args.poll_sec))
            while not stop_requested.is_set():
                stop_requested.wait(timeout=poll_sec)
            ctrl.stop_background(timeout=10.0)
            return 0

        parser.error(f"Unknown command: {cmd}")
        return 2
    except (
        PairingBundleError,
        LocalPathSecurityError,
        TlsPinMismatchError,
        RedirectDisallowedError,
        NasApiError,
        OSError,
    ) as exc:
        err_code = getattr(exc, "error_code", None) or getattr(exc, "code", None) or type(exc).__name__
        err_msg = redact_sensitive_text(str(exc))
        err_payload = {"ok": False, "errorCode": err_code, "error": err_msg}
        if sys.stderr is not None:
            if as_json:
                print(json.dumps(err_payload, ensure_ascii=False, indent=2), file=sys.stderr)
            else:
                print(f"[{err_code}] {err_msg}", file=sys.stderr)
        return 1
    finally:
        if cmd != "gui" and cmd != "gui-smoke":
            ctrl.close()
