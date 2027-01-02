#!/usr/bin/env python3
"""Exercise the signed Linux installation via Chromium and a separate companion CLI.

The caller supplies a repaired synthetic NAS root, a mounted test pool and a
private /run for the production Unix sockets. systemd is replaced by explicit
process supervision. The Linux CLI is a protocol client, not a Windows package.
"""

import argparse
import errno
import http.client
import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

if __package__:
    from .chromium_cdp import CDPClient, find_chromium_binary
else:
    from chromium_cdp import CDPClient, find_chromium_binary


@contextmanager
def running(command, cwd, **kwargs):
    child = subprocess.Popen(command, cwd=cwd, **kwargs)
    try:
        yield child
    finally:
        child.terminate()
        try:
            child.wait(timeout=8)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def wait_for(check, description):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(0.1)
    raise AssertionError(f"Timed out waiting for {description}")


class _ChromeStartupError(RuntimeError):
    pass


def _wait_chrome_tab(child, profile: Path, *, timeout: float = 45.0):
    port_file = profile / "DevToolsActivePort"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    phase = "DevToolsActivePort"
    while time.monotonic() < deadline:
        code = child.poll()
        if code is not None:
            raise _ChromeStartupError(f"Chrome exited ({code}) before {phase}")
        try:
            port = int(port_file.read_text(encoding="utf-8").splitlines()[0])
        except (OSError, ValueError, IndexError):
            port = 0
        if 1 <= port <= 65535:
            phase = "DevTools page target"
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                with opener.open(
                    f"http://127.0.0.1:{port}/json/list", timeout=min(2.0, remaining)
                ) as response:
                    targets = json.load(response)
                if isinstance(targets, list):
                    for tab in targets:
                        if (
                            isinstance(tab, dict)
                            and tab.get("type") == "page"
                            and isinstance(tab.get("webSocketDebuggerUrl"), str)
                            and tab["webSocketDebuggerUrl"]
                            and time.monotonic() < deadline
                            and child.poll() is None
                        ):
                            return tab
            except (OSError, ValueError, http.client.HTTPException):
                pass
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.1, remaining))
    code = child.poll()
    if code is not None:
        raise _ChromeStartupError(f"Chrome exited ({code}) before {phase}")
    raise _ChromeStartupError(f"Timed out waiting for Chrome {phase}")


def _stop_chrome(child):
    if child.poll() is None:
        try:
            child.terminate()
        except ProcessLookupError:
            pass
    try:
        child.wait(timeout=8)
    except subprocess.TimeoutExpired:
        try:
            child.kill()
        except ProcessLookupError:
            pass
        child.wait(timeout=8)


@contextmanager
def _chrome_profile(work: Path):
    directory = tempfile.TemporaryDirectory(prefix="chrome-", dir=work)
    try:
        yield Path(directory.name)
    finally:
        # A Chrome helper can still write between scandir and rmdir after the
        # browser process has been reaped. Retry only removal of this profile.
        for delay in (0.05, 0.1, 0.2, None):
            try:
                directory.cleanup()
                break
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY or delay is None:
                    raise
                time.sleep(delay)


@contextmanager
def _ready_chrome(work: Path, command_for):
    failures = []
    for attempt in range(2):
        with (
            _chrome_profile(work) as profile,
            tempfile.TemporaryFile(mode="w+b", dir=work) as stderr,
            ExitStack() as startup,
        ):
            child = subprocess.Popen(
                command_for(profile), cwd=work,
                stdout=subprocess.DEVNULL, stderr=stderr,
            )
            startup.callback(_stop_chrome, child)
            try:
                tab = _wait_chrome_tab(child, profile)
            except _ChromeStartupError as exc:
                failure = str(exc)
            else:
                yield tab
                return
            # Stop and reap before retrying or reading diagnostics from the shared fd.
            startup.close()
            stderr.seek(0, os.SEEK_END)
            stderr.seek(max(0, stderr.tell() - 2048))
            tail = stderr.read(2048).decode("utf-8", errors="replace").strip()
            suffix = f"; startup stderr tail: {tail}" if tail else ""
            failures.append(f"attempt {attempt + 1}: {failure}{suffix}")
    raise RuntimeError("Chrome startup failed: " + " | ".join(failures))


def run(root: Path, companion: Path, work: Path, install_password: str):
    hub = root / "data/plugin/plugin-hub"
    plugin = root / "data/plugin/pcbackup"
    pool = root / "nas/pool0"
    if root == Path("/") or not os.path.ismount(pool):
        raise ValueError("Pass the synthetic installation root with its mounted test pool")
    nas_data = pool / "u10001/data"
    logical_root = "/nas/pool0/u10001/data"
    sources = ("Photos", "Documents")
    for name in sources:
        (nas_data / name).mkdir(parents=True)
        (work / name).mkdir()
    original = bytes(range(256)) * 7
    (work / sources[0] / "sample.bin").write_bytes(original)
    saved = nas_data / sources[0] / "sample.bin"

    # -I excludes the source working directory, PYTHONPATH and user site-packages.
    installed_module = [
        sys.executable, "-IB", "-c",
        "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); "
        "runpy.run_module(sys.argv.pop(1),run_name='__main__',alter_sys=True)",
        str(hub / "current"),
    ]
    hub_args = ["--root", str(root), "--user-id", "u10001", "--catalog-dir", str(hub / "catalog"),
                "--public-key", str(hub / "trusted-repository-public.pem")]
    def cli(*args):
        result = subprocess.run([sys.executable, "-IB", str(companion), "--data-dir", str(work / "client"),
                                 *args, "--json"], cwd=work, check=True, stdout=subprocess.PIPE, timeout=30)
        return json.loads(result.stdout)

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    origin = f"https://127.0.0.1:{port}"
    gid = str(os.getgid())
    with ExitStack() as stack:
        pc_process = stack.enter_context(running([
            sys.executable, "-IB", str(plugin / "current/server.py"), "--port", "0",
            "--state-dir", str(root / "data/backup/plugins/pcbackup/state"), "--pool-mount", str(pool),
            "--ui-dir", str(plugin / "current/ui"), "--socket-group", gid,
            "--native-access-file", str(plugin / "native-access.json"),
            "--proxy-token-file", str(plugin / "gateway-proxy-token"),
        ], work))
        hub_process = stack.enter_context(running([
            *installed_module, "hub.server", *hub_args, "--port", "0", "--socket-group", gid,
            "--native-access-file", str(hub / "native-access.json"),
            "--proxy-token-file", str(hub / "gateway-proxy-token"),
            "--lan-tls-host", "127.0.0.1", "--lan-tls-port", str(port),
        ], work))
        def ready():
            if pc_process.poll() is not None or hub_process.poll() is not None:
                raise RuntimeError("An installed runtime exited before its listener was ready")
            if not Path("/run/xiaomi-pcbackup/http.sock").is_socket():
                return False
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    return True
            except ConnectionRefusedError:
                return False
        wait_for(ready, "installed PC Unix socket and Hub LAN listener")

        tab = stack.enter_context(_ready_chrome(work, lambda profile: [
            find_chromium_binary(), "--headless=new", "--remote-debugging-port=0",
            f"--user-data-dir={profile}", "--no-sandbox", "--no-first-run", "--no-proxy-server",
            "--disable-dev-shm-usage", "--disable-background-networking", "--ignore-certificate-errors", "about:blank",
        ]))
        browser = stack.enter_context(closing(CDPClient(tab["webSocketDebuggerUrl"])))
        def expect(js):
            return wait_for(lambda: browser.eval_js(js), js)

        def element(selector):
            return f"document.querySelector({json.dumps(selector)})"

        def click(selector):
            e = element(selector)
            expect(f"{e} && !{e}.disabled")
            browser.eval_js(f"{e}.click()")

        def fill(selector, text):
            e = element(selector)
            expect(f"Boolean({e})")
            browser.eval_js(f"{e}.focus(); {e}.select()")
            browser.call("Input.insertText", {"text": text})

        def submit_login(password):
            fill("#lan-user-id", "u10001")
            fill("#lan-password", password)
            click(".hg-lan-auth-card [type=submit]")

        def reset_password(password):
            fill("#new-lan-password", password)
            fill("#confirm-lan-password", password)
            click("#saveLanPasswordBtn")
            expect("Boolean(document.querySelector('#pluginGrid'))")

        card = '[data-plugin-id="pcbackup"]'
        browser.call("Page.navigate", {"url": origin})
        submit_login(install_password)
        expect("Boolean(document.querySelector('#pluginGrid'))")
        click("#hubMoreMenuBtn")
        expect("document.querySelector('#changeLanPasswordBtn')?.textContent.trim() === '重置密码'")
        click("#changeLanPasswordBtn")
        new_password = secrets.token_urlsafe(24)
        fill("#new-lan-password", new_password)
        fill("#confirm-lan-password", new_password + "-mismatch")
        click("#saveLanPasswordBtn")
        expect("document.querySelector('.hg-lan-auth-card [role=alert]')?.textContent.includes('不一致')")
        reset_password(new_password)
        click("#hubMoreMenuBtn")
        click("#lanLogoutBtn")
        submit_login(install_password)
        expect("Boolean(document.querySelector('.hg-lan-auth-card [role=alert]'))")
        submit_login(new_password)
        expect("Boolean(document.querySelector('#pluginGrid'))")
        print("Installed Hub: reset password from the market, rejected the old password and signed back in")

        # Exercise first access while the installed service is running, in this synthetic NAS only.
        auth_file = hub / "security/lan-auth.json"
        for state in ("missing", "corrupt"):
            if state == "missing":
                auth_file.unlink()
            else:
                auth_file.write_text("{", encoding="utf-8")
            browser.call("Page.reload", {"ignoreCache": True})
            expect("Boolean(document.querySelector('#new-lan-password'))")
            assert browser.eval_js("!document.querySelector('#lan-user-id, #pluginGrid, #current-lan-password')")
            reset_password(secrets.token_urlsafe(24))
            print(f"Installed Hub: forced password setup for {state} credentials and returned to the market")

        click(card + " .hg-btn-open-main")
        click("#pcbackup-open-pairing-btn")
        fill("#pcbackup-pairing-nas-url", origin)
        click('[data-testid="pcbackup-generate-pairing-btn"]')
        bundle = expect("document.querySelector('#pcbackup-pairing-bundle-text')?.value")
        bundle_file = work / "pairing"
        bundle_file.write_text(bundle)
        cli("pair", "--bundle-file", str(bundle_file), "--device-name", "Linux E2E")
        source_ids = [cli("authorize-dir", "--path", str(work / name), "--label", name)["source"]["sourceId"]
                      for name in sources]
        cli("status", "--refresh")
        browser.call("Page.reload", {"ignoreCache": True})
        source_options = "document.querySelectorAll('[data-testid^=pcbackup-source-select-option-]').length"
        click("#pcbackup-source-select")
        expect(f"{source_options} === 2")
        click("#pcbackup-source-select")
        expect(f"{source_options} === 0")
        target = element("#pcbackup-nas-target-input")
        create = element('[data-testid="pcbackup-create-job-btn"]')
        error = element('[data-testid="pcbackup-create-job-error"]')
        jobs = "Array.from(document.querySelectorAll('[data-testid^=pcbackup-trigger-]'))"
        assert browser.eval_js(f"{target}.value === '' && !{create}.disabled"), "A NAS target must be chosen explicitly"
        click('[data-testid="pcbackup-create-job-btn"]')
        expect(
            f"Boolean({error}) && {error}.getAttribute('role') === 'alert' "
            f"&& {target}.getAttribute('aria-invalid') === 'true' "
            f"&& {target}.getAttribute('aria-describedby') === {error}.id "
            f"&& {jobs}.length === 0"
        )

        job_ids = []
        for index, name in enumerate(sources):
            click("#pcbackup-source-select")
            click(f'[data-testid="pcbackup-source-select-option-{source_ids[index]}"]')
            expect(f"{source_options} === 0")
            click("#pcbackup-choose-nas-btn")
            if index:
                click('[data-testid="folder-browser-up-btn"]')
            path = f"{logical_root}/{name}"
            click(f'[data-testid="folder-item-{path}"]')
            click('[data-testid="folder-browser-confirm"]')
            expect(f"{target}.value === {json.dumps(path)} && !{error}")
            click('[data-testid="pcbackup-create-job-btn"]')
            expect(f"{jobs}.length === {index + 1}")
            ids = browser.eval_js(f"{jobs}.map(e => e.dataset.testid.slice('pcbackup-trigger-'.length))")
            job_ids.append(next(j for j in ids if j not in job_ids))
        click(f'[data-testid="pcbackup-trigger-{job_ids[0]}"]')
        cli("sync", "--job-id", job_ids[0], "--once")
        assert saved.read_bytes() == original, "NAS bytes differ from the local source"
        browser.call("Page.reload", {"ignoreCache": True})
        status = element(f'[data-testid="pcbackup-job-status-{job_ids[0]}"]')
        expect(f"{status}?.textContent.trim() === '已完成'")
        expect(f"{jobs}.length === 2")
        print("Installed PC Backup: two browser-selected targets, verified file bytes, completed after reload")

        # The isolated installer manages files and registry; no host systemd is involved.
        pc_process.terminate()
        pc_process.wait(timeout=8)
        subprocess.run([*installed_module, "hub.cli", *hub_args, "--no-system", "uninstall", "pcbackup"],
                       cwd=work, check=True, stdout=subprocess.DEVNULL, timeout=30)
        browser.call("Page.navigate", {"url": origin})
        expect(f"Boolean({element(card + ' .hg-btn-full')})")
        assert saved.read_bytes() == original, "Default uninstall must preserve the user's backup"
        print("Default uninstall: catalog offers installation again and user bytes are unchanged")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nas-root", type=Path, required=True)
    parser.add_argument("--companion", type=Path, required=True)
    parser.add_argument("--lan-password-file", type=Path, required=True, help="Test password supplied during Hub installation")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="pcbackup-installed-") as tmp:
        run(args.nas_root.resolve(), args.companion.resolve(), Path(tmp),
            args.lan_password_file.read_text(encoding="utf-8").removesuffix("\n"))
