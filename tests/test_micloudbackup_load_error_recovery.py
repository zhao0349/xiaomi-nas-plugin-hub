"""Browser component regression tests for MiCloudBackupWorkbench load-error panel, neutral toolbar, and 200 -> 503 -> 200 recovery."""

from __future__ import annotations

import json
import mimetypes
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from scripts.chromium_cdp import CDPClient, find_chromium_binary

REPO_ROOT = Path(__file__).resolve().parents[1]
UI_ROOT = REPO_ROOT / "adapters" / "micloudbackup" / "ui"
_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def _synthetic_account() -> dict[str, Any]:
    return {
        "accountId": "acct-synth-1",
        "maskedUserId": "100***001",
        "nickname": "合成测试账号",
        "status": "ok",
        "loginMethod": "qr",
        "quotaUsedBytes": 2 * 1024**3,
        "quotaTotalBytes": 50 * 1024**3,
        "quotaLevel": "50GB",
        "quotaStatus": "ok",
        "e2eeStatus": "closed",
        "e2eeUnlocked": False,
        "maxAppKeyVersion": None,
        "localMaxAppKeyVersion": None,
        "lastCheckAt": 1767225600,
        "lastError": "",
        "realtimeStatus": "disabled",
        "realtimeLastEventAt": None,
    }


def _synthetic_task(task_id: str, name: str) -> dict[str, Any]:
    return {
        "id": task_id,
        "name": name,
        "accountId": "acct-synth-1",
        "accountLabel": "合成测试账号",
        "taskType": "gallery",
        "targetDir": "/nas/pool0/u10001/data/MiCloudBackup",
        "selectedAlbumIds": [],
        "selectedSharedAlbumIds": [],
        "includePrivateAlbum": False,
        "privateParentPath": "",
        "privateFolderName": "",
        "privateHideDot": True,
        "privateEffectivePath": "",
        "dirPreset": "album_flat",
        "mediaFilter": "all",
        "schedule": "daily",
        "dailyTime": "03:00",
        "speedLimitKBps": 0,
        "exifBackfillJpeg": True,
        "enabled": True,
        "syncedCount": 42,
        "failedCount": 0,
        "lastVerifySummary": None,
        "lastRunAt": 1767225600,
        "lastRunStatus": "completed",
        "lastRunMessage": "已同步 42 项",
        "runtimeState": "idle",
        "progress": None,
    }


def _synthetic_run() -> dict[str, Any]:
    return {
        "runId": "run-synth-1",
        "taskId": "task-synth-1",
        "accountId": "acct-synth-1",
        "taskName": "合成相册备份",
        "triggerType": "manual",
        "status": "completed",
        "startedAt": 1767225500,
        "finishedAt": 1767225600,
        "downloadedCount": 42,
        "skippedCount": 0,
        "failedCount": 0,
        "bytesTransferred": 128 * 1024 * 1024,
        "message": "同步完成",
    }


def _synthetic_state(task_count: int = 1) -> dict[str, Any]:
    tasks = [_synthetic_task("task-synth-1", "合成相册备份")]
    if task_count >= 2:
        tasks.append(_synthetic_task("task-synth-2", "合成相册备份二"))
    return {
        "ok": True,
        "defaultDataRoot": "/nas/pool0/u10001/data/MiCloudBackup",
        "runHistoryLimit": 50,
        "queue": {"activeTaskId": None, "queuedTaskIds": []},
        "accounts": [_synthetic_account()],
        "tasks": tasks,
        "recentRuns": [_synthetic_run()],
    }


class _SyntheticMiCloudHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None:
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_file(self, path: Path) -> None:
        if not path.is_file():
            self.send_response(404)
            self.end_headers()
            return
        body = path.read_bytes()
        mime, _ = mimetypes.guess_type(path.name)
        self.send_response(200)
        self.send_header("Content-Type", f"{mime or 'application/octet-stream'}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        server: _SyntheticMiCloudServer = self.server  # type: ignore[assignment]
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        prefix = "/plugin/u10001/micloudbackup"
        if path.startswith(prefix):
            path = path[len(prefix):] or "/"

        if path == "/api/state":
            server.request_log.append("/api/state")
            if server.state_status != 200:
                self._send_json(server.state_status, {"ok": False, "error": server.state_error})
                return
            self._send_json(200, _synthetic_state(server.task_count))
            return

        if path == "/api/tasks":
            server.request_log.append("/api/tasks")
            if server.tasks_status != 200:
                self._send_json(server.tasks_status, {"ok": False, "error": server.tasks_error})
                return
            state = _synthetic_state(server.task_count)
            self._send_json(
                200,
                {
                    "ok": True,
                    "defaultDataRoot": state["defaultDataRoot"],
                    "queue": state["queue"],
                    "tasks": state["tasks"],
                },
            )
            return

        if path == "/api/accounts":
            server.request_log.append("/api/accounts")
            if server.accounts_status != 200:
                self._send_json(server.accounts_status, {"ok": False, "error": server.accounts_error})
                return
            self._send_json(200, {"ok": True, "accounts": [_synthetic_account()]})
            return

        rel = path.lstrip("/")
        if not rel:
            rel = "index.html"
        target = (UI_ROOT / rel).resolve()
        if not str(target).startswith(str(UI_ROOT.resolve())):
            self.send_response(403)
            self.end_headers()
            return
        self._send_file(target)


class _SyntheticMiCloudServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _SyntheticMiCloudHandler)
        self.state_status = 200
        self.state_error = "Synthetic /api/state 503"
        self.tasks_status = 200
        self.tasks_error = "Synthetic /api/tasks 503"
        self.accounts_status = 200
        self.accounts_error = "Synthetic /api/accounts 503"
        self.task_count = 1
        self.request_log: list[str] = []


def _launch_cdp(root: Path, width: int = 1280, height: int = 900) -> tuple[subprocess.Popen[bytes], CDPClient]:
    chrome_bin = find_chromium_binary()
    prof = root / "chrome-prof"
    prof.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            chrome_bin,
            "--headless=new",
            "--remote-debugging-port=0",
            "--remote-allow-origins=*",
            f"--user-data-dir={prof}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-dev-shm-usage",
            "--password-store=basic",
            "--use-mock-keychain",
            "--disable-sync",
            "--disable-extensions",
            "--disable-gpu",
            "--no-sandbox",
            "--hide-scrollbars",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    port_f = prof / "DevToolsActivePort"
    deadline = time.time() + 30.0
    cdp_port: int | None = None
    ws_url = ""
    while time.time() < deadline and proc.poll() is None:
        if cdp_port is None and port_f.is_file():
            lines = port_f.read_text(encoding="utf-8").splitlines()
            if lines and lines[0].strip().isdigit():
                cdp_port = int(lines[0].strip())
        if cdp_port is not None:
            try:
                with _NO_PROXY_OPEN(f"http://127.0.0.1:{cdp_port}/json/list", timeout=2.0) as resp:
                    targets = [
                        t
                        for t in json.loads(resp.read().decode("utf-8"))
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                    ]
                    if targets:
                        ws_url = str(targets[0]["webSocketDebuggerUrl"])
                        break
            except Exception:
                pass
        time.sleep(0.15)
    if not ws_url:
        proc.terminate()
        proc.wait(timeout=5)
        raise RuntimeError("Timed out waiting for headless Chromium CDP target")
    cdp = CDPClient(ws_url)
    cdp.call("Page.enable")
    cdp.call("Runtime.enable")
    cdp.call("DOM.enable")
    cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {
            "width": width,
            "height": height,
            "deviceScaleFactor": 1.0,
            "mobile": width <= 430,
            "screenWidth": width,
            "screenHeight": height,
        },
    )
    return proc, cdp


class MiCloudBackupLoadErrorRecoveryTest(unittest.TestCase):
    def _with_env(self, callback: Any) -> None:
        try:
            find_chromium_binary()
        except RuntimeError as exc:
            self.skipTest(str(exc))

        self.assertTrue((UI_ROOT / "index.html").is_file(), "Built micloudbackup UI must exist")

        with tempfile.TemporaryDirectory(prefix="mcb-load-err-") as tmp:
            root = Path(tmp)
            srv = _SyntheticMiCloudServer()
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            proc: subprocess.Popen[bytes] | None = None
            cdp: CDPClient | None = None
            try:
                proc, cdp = _launch_cdp(root)
                callback(srv, cdp, f"http://127.0.0.1:{srv.server_port}/plugin/u10001/micloudbackup/")
            finally:
                if cdp is not None:
                    try:
                        cdp.close()
                    except Exception:
                        pass
                if proc is not None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                srv.shutdown()
                srv.server_close()

    def _eval(self, cdp: CDPClient, expr: str) -> Any:
        res = cdp.call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
        )
        exc = res.get("exceptionDetails")
        if exc:
            raise AssertionError(f"JS exception: {exc}")
        return res.get("result", {}).get("value")

    def _wait_until(self, cdp: CDPClient, expr: str, timeout: float = 12.0) -> Any:
        deadline = time.time() + timeout
        last: Any = None
        while time.time() < deadline:
            last = self._eval(cdp, expr)
            if last:
                return last
            time.sleep(0.12)
        raise AssertionError(f"Timed out waiting for condition: {expr} (last={last!r})")

    def _snapshot_dom(self, cdp: CDPClient) -> dict[str, Any]:
        return self._eval(
            cdp,
            """(() => {
              const tabs = Array.from(document.querySelectorAll('[role="tab"]')).map((el) => ({
                id: el.id,
                text: (el.textContent || '').replace(/\\s+/g, ' ').trim(),
                selected: el.getAttribute('aria-selected') === 'true',
                badgeCount: el.querySelectorAll('.hg-segmented-count').length,
              }));
              const alerts = Array.from(document.querySelectorAll('[role="alert"]'))
                .filter((el) => !el.hidden && el.offsetParent !== null && !el.classList.contains('hg-sr-only'))
                .map((el) => ({
                  testId: el.getAttribute('data-testid') || '',
                  text: (el.textContent || '').replace(/\\s+/g, ' ').trim(),
                }));
              const batchBtn = document.querySelector('[data-testid="mcb-batch-manage-btn"]');
              const addTaskBtn = document.querySelector('[data-testid="mcb-add-task-btn"]');
              const addAcctBtn = document.querySelector('[data-testid="mcb-add-account-btn"]');
              const errorPanel = document.querySelector('[data-testid="mcb-error-state"]');
              const errorBanner = document.querySelector('[data-testid="mcb-error-banner"]');
              const retryBtn = document.querySelector('[data-testid="mcb-error-retry-btn"]');
              const bodyText = (document.body.innerText || '').replace(/\\s+/g, ' ');
              return {
                tabs,
                alerts,
                hasErrorPanel: Boolean(errorPanel),
                errorPanelText: errorPanel ? (errorPanel.textContent || '').replace(/\\s+/g, ' ').trim() : '',
                hasErrorBanner: Boolean(errorBanner),
                errorBannerText: errorBanner ? (errorBanner.textContent || '').replace(/\\s+/g, ' ').trim() : '',
                retryBtnText: retryBtn ? (retryBtn.textContent || '').replace(/\\s+/g, ' ').trim() : '',
                retryBtnDisabled: retryBtn ? Boolean(retryBtn.disabled) : null,
                batchDisabled: batchBtn ? Boolean(batchBtn.disabled) : null,
                addTaskDisabled: addTaskBtn ? Boolean(addTaskBtn.disabled) : null,
                addTaskText: addTaskBtn ? (addTaskBtn.textContent || '').replace(/\\s+/g, ' ').trim() : '',
                addTaskAria: addTaskBtn ? (addTaskBtn.getAttribute('aria-label') || '') : '',
                addAcctDisabled: addAcctBtn ? Boolean(addAcctBtn.disabled) : null,
                overflowPx: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                bodyText,
              };
            })()""",
        )

    def test_initial_503_across_three_tabs_and_recovery_200(self) -> None:
        def run(srv: _SyntheticMiCloudServer, cdp: CDPClient, url: str) -> None:
            srv.state_status = 503
            srv.state_error = "Synthetic 503 initial outage"
            cdp.call("Page.navigate", {"url": url})
            self._wait_until(cdp, "Boolean(document.querySelector('[data-testid=\"mcb-error-state\"]'))")

            # 1. Tasks tab: centered panel, single role="alert", neutral disabled toolbar, no tab counts
            snap = self._snapshot_dom(cdp)
            self.assertTrue(snap["hasErrorPanel"])
            self.assertFalse(snap["hasErrorBanner"])
            self.assertEqual(len(snap["alerts"]), 1)
            self.assertIn("Synthetic 503 initial outage", snap["alerts"][0]["text"])
            self.assertIn("无法读取小米云备份状态", snap["errorPanelText"])
            self.assertIn("未能连接到备份服务，现有账号与任务配置未受影响", snap["errorPanelText"])
            self.assertEqual(snap["retryBtnText"], "重新读取")
            self.assertFalse(snap["retryBtnDisabled"])
            self.assertTrue(snap["batchDisabled"])
            self.assertTrue(snap["addTaskDisabled"])
            self.assertEqual(snap["addTaskText"], "新建备份任务")
            self.assertEqual(snap["addTaskAria"], "新建备份任务")
            self.assertNotIn("先添加小米账号", snap["bodyText"])
            self.assertNotIn("暂无备份任务", snap["bodyText"])
            self.assertEqual([t["badgeCount"] for t in snap["tabs"]], [0, 0, 0])
            self.assertEqual([t["text"] for t in snap["tabs"]], ["备份任务", "小米账号", "运行记录"])
            self.assertLessEqual(snap["overflowPx"], 0)

            # 2. Accounts tab: same error panel, add-account button disabled, no counts or empty onboarding
            self._eval(cdp, "document.getElementById('mcb-main-tab-accounts').click()")
            self._wait_until(cdp, "Boolean(document.querySelector('[data-testid=\"mcb-add-account-btn\"]'))")
            acct_snap = self._snapshot_dom(cdp)
            self.assertTrue(acct_snap["hasErrorPanel"])
            self.assertEqual(len(acct_snap["alerts"]), 1)
            self.assertTrue(acct_snap["addAcctDisabled"])
            self.assertNotIn("尚未连接小米账号", acct_snap["bodyText"])
            self.assertEqual([t["badgeCount"] for t in acct_snap["tabs"]], [0, 0, 0])

            # 3. Runs tab: same error panel, no counts or empty run history copy
            self._eval(cdp, "document.getElementById('mcb-main-tab-runs').click()")
            self._wait_until(
                cdp,
                "document.getElementById('mcb-main-tab-runs').getAttribute('aria-selected') === 'true'",
            )
            runs_snap = self._snapshot_dom(cdp)
            self.assertTrue(runs_snap["hasErrorPanel"])
            self.assertEqual(len(runs_snap["alerts"]), 1)
            self.assertNotIn("暂无运行记录", runs_snap["bodyText"])
            self.assertEqual([t["badgeCount"] for t in runs_snap["tabs"]], [0, 0, 0])

            # Check mobile 390px viewport has zero horizontal overflow in error-panel mode
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 390, "height": 844, "deviceScaleFactor": 1.0, "mobile": True, "screenWidth": 390, "screenHeight": 844},
            )
            mobile_snap = self._snapshot_dom(cdp)
            self.assertLessEqual(mobile_snap["overflowPx"], 0)
            cdp.call(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1280, "height": 900, "deviceScaleFactor": 1.0, "mobile": False, "screenWidth": 1280, "screenHeight": 900},
            )

            # 4. Recover /api/state to 200 and click 「重新读取」 from tasks tab
            self._eval(cdp, "document.getElementById('mcb-main-tab-tasks').click()")
            self._wait_until(
                cdp,
                "document.getElementById('mcb-main-tab-tasks').getAttribute('aria-selected') === 'true'",
            )
            srv.state_status = 200
            self._eval(cdp, "document.querySelector('[data-testid=\"mcb-error-retry-btn\"]').click()")
            self._wait_until(
                cdp,
                "!document.querySelector('[data-testid=\"mcb-error-state\"]') && Boolean(document.body && document.body.innerText.includes('合成相册备份'))",
            )

            recovered = self._snapshot_dom(cdp)
            self.assertFalse(recovered["hasErrorPanel"])
            self.assertFalse(recovered["hasErrorBanner"])
            self.assertEqual(len(recovered["alerts"]), 0)
            self.assertFalse(recovered["batchDisabled"])
            self.assertFalse(recovered["addTaskDisabled"])
            self.assertEqual(recovered["addTaskText"], "新建备份任务")
            self.assertEqual([t["badgeCount"] for t in recovered["tabs"]], [1, 1, 1])
            self.assertIn("合成相册备份", recovered["bodyText"])

        self._with_env(run)

    def test_loaded_200_to_503_to_manual_full_read_200_clears_error(self) -> None:
        def run(srv: _SyntheticMiCloudServer, cdp: CDPClient, url: str) -> None:
            # 1. Initial 200 load with 1 task
            srv.state_status = 200
            srv.task_count = 1
            cdp.call("Page.navigate", {"url": url})
            self._wait_until(cdp, "Boolean(document.body && document.body.innerText.includes('合成相册备份'))")

            initial = self._snapshot_dom(cdp)
            self.assertFalse(initial["hasErrorPanel"])
            self.assertFalse(initial["hasErrorBanner"])
            self.assertEqual(len(initial["alerts"]), 0)
            self.assertEqual([t["badgeCount"] for t in initial["tabs"]], [1, 1, 1])

            # 2. Switch /api/tasks and /api/state to 503 and click toolbar 「刷新」
            srv.tasks_status = 503
            srv.tasks_error = "Synthetic 503 refresh failure"
            srv.state_status = 503
            srv.state_error = "Synthetic 503 refresh failure"
            self._eval(cdp, "document.querySelector('[data-testid=\"mcb-refresh-btn\"]').click()")
            self._wait_until(cdp, "Boolean(document.querySelector('[data-testid=\"mcb-error-banner\"]'))")

            degraded = self._snapshot_dom(cdp)
            self.assertFalse(degraded["hasErrorPanel"])
            self.assertTrue(degraded["hasErrorBanner"])
            self.assertIn("Synthetic 503 refresh failure", degraded["errorBannerText"])
            self.assertEqual(len(degraded["alerts"]), 1)
            # Loaded snapshot and enabled toolbar actions remain preserved
            self.assertIn("合成相册备份", degraded["bodyText"])
            self.assertEqual([t["badgeCount"] for t in degraded["tabs"]], [1, 1, 1])
            self.assertFalse(degraded["batchDisabled"])
            self.assertFalse(degraded["addTaskDisabled"])

            # 3. Restore /api/tasks to 200 with 2 tasks and trigger same-tab retry via inline retry button
            srv.state_status = 200
            srv.tasks_status = 200
            srv.task_count = 2
            tasks_calls_before = srv.request_log.count("/api/tasks")
            state_calls_before = srv.request_log.count("/api/state")
            self._eval(cdp, "document.querySelector('[data-testid=\"mcb-error-retry-btn\"]').click()")
            self._wait_until(
                cdp,
                "!document.querySelector('[data-testid=\"mcb-error-banner\"]') && Boolean(document.body && document.body.innerText.includes('合成相册备份二'))",
            )

            self.assertGreater(srv.request_log.count("/api/tasks"), tasks_calls_before)
            self.assertEqual(srv.request_log.count("/api/state"), state_calls_before)
            recovered = self._snapshot_dom(cdp)
            self.assertFalse(recovered["hasErrorPanel"])
            self.assertFalse(recovered["hasErrorBanner"])
            self.assertEqual(len(recovered["alerts"]), 0)
            self.assertIn("合成相册备份", recovered["bodyText"])
            self.assertIn("合成相册备份二", recovered["bodyText"])
            self.assertEqual([t["badgeCount"] for t in recovered["tabs"]], [1, 1, 1])
            self.assertLessEqual(recovered["overflowPx"], 0)

        self._with_env(run)

    def test_state_503_preserved_after_partial_tasks_200_and_retried_via_state(self) -> None:
        def run(srv: _SyntheticMiCloudServer, cdp: CDPClient, url: str) -> None:
            # 1. Initial 200 load with 1 task
            srv.state_status = 200
            srv.task_count = 1
            cdp.call("Page.navigate", {"url": url})
            self._wait_until(cdp, "Boolean(document.body && document.body.innerText.includes('合成相册备份'))")

            # 2. Trigger full /api/state 503 on runs tab (keeps state failing)
            self._eval(cdp, "document.getElementById('mcb-main-tab-runs').click()")
            self._wait_until(
                cdp,
                "document.getElementById('mcb-main-tab-runs').getAttribute('aria-selected') === 'true'",
            )
            srv.state_status = 503
            srv.state_error = "Synthetic state 503"
            self._eval(cdp, "document.querySelector('[data-testid=\"mcb-refresh-btn\"]').click()")
            self._wait_until(cdp, "Boolean(document.querySelector('[data-testid=\"mcb-error-banner\"]'))")

            # 3. Switch back to tasks tab and manually refresh /api/tasks (200 with 2 tasks) while /api/state remains 503
            self._eval(cdp, "document.getElementById('mcb-main-tab-tasks').click()")
            self._wait_until(
                cdp,
                "document.getElementById('mcb-main-tab-tasks').getAttribute('aria-selected') === 'true'",
            )
            srv.tasks_status = 200
            srv.task_count = 2
            tasks_calls_before = srv.request_log.count("/api/tasks")
            self._eval(cdp, "document.querySelector('[data-testid=\"mcb-refresh-btn\"]').click()")
            self._wait_until(
                cdp,
                "Boolean(document.body && document.body.innerText.includes('合成相册备份二'))",
            )
            self.assertGreater(srv.request_log.count("/api/tasks"), tasks_calls_before)

            # Task list updated, but inline error MUST still show state 503
            after_partial = self._snapshot_dom(cdp)
            self.assertTrue(after_partial["hasErrorBanner"])
            self.assertIn("Synthetic state 503", after_partial["errorBannerText"])
            self.assertIn("合成相册备份二", after_partial["bodyText"])

            # 4. Restore /api/state to 200 and click inline retry -> retries /api/state and clears error
            srv.state_status = 200
            state_calls_before = srv.request_log.count("/api/state")
            self._eval(cdp, "document.querySelector('[data-testid=\"mcb-error-retry-btn\"]').click()")
            self._wait_until(cdp, "!document.querySelector('[data-testid=\"mcb-error-banner\"]')")
            self.assertGreater(srv.request_log.count("/api/state"), state_calls_before)

            recovered = self._snapshot_dom(cdp)
            self.assertFalse(recovered["hasErrorBanner"])
            self.assertEqual(len(recovered["alerts"]), 0)
            self.assertIn("合成相册备份二", recovered["bodyText"])

        self._with_env(run)

    def test_accounts_503_preserved_after_tasks_200_and_cross_tab_retry_uses_state(self) -> None:
        def run(srv: _SyntheticMiCloudServer, cdp: CDPClient, url: str) -> None:
            # 1. Initial 200 load with 1 task
            srv.state_status = 200
            srv.task_count = 1
            cdp.call("Page.navigate", {"url": url})
            self._wait_until(cdp, "Boolean(document.body && document.body.innerText.includes('合成相册备份'))")

            # 2. Switch to accounts tab and trigger /api/accounts 503
            self._eval(cdp, "document.getElementById('mcb-main-tab-accounts').click()")
            self._wait_until(
                cdp,
                "document.getElementById('mcb-main-tab-accounts').getAttribute('aria-selected') === 'true'",
            )
            srv.accounts_status = 503
            srv.accounts_error = "Synthetic accounts 503"
            self._eval(cdp, "document.querySelector('[data-testid=\"mcb-refresh-btn\"]').click()")
            self._wait_until(cdp, "Boolean(document.querySelector('[data-testid=\"mcb-error-banner\"]'))")

            # 3. Same-tab partial retry on accounts tab calls /api/accounts (not /api/state) and clears error
            srv.accounts_status = 200
            accounts_calls_before = srv.request_log.count("/api/accounts")
            state_calls_before = srv.request_log.count("/api/state")
            self._eval(cdp, "document.querySelector('[data-testid=\"mcb-error-retry-btn\"]').click()")
            self._wait_until(cdp, "!document.querySelector('[data-testid=\"mcb-error-banner\"]')")
            self.assertGreater(srv.request_log.count("/api/accounts"), accounts_calls_before)
            self.assertEqual(srv.request_log.count("/api/state"), state_calls_before)

            # 4. Trigger /api/accounts 503 again, then switch to tasks tab and refresh /api/tasks (200 with 2 tasks)
            srv.accounts_status = 503
            self._eval(cdp, "document.querySelector('[data-testid=\"mcb-refresh-btn\"]').click()")
            self._wait_until(cdp, "Boolean(document.querySelector('[data-testid=\"mcb-error-banner\"]'))")

            self._eval(cdp, "document.getElementById('mcb-main-tab-tasks').click()")
            self._wait_until(
                cdp,
                "document.getElementById('mcb-main-tab-tasks').getAttribute('aria-selected') === 'true'",
            )
            srv.tasks_status = 200
            srv.task_count = 2
            tasks_calls_before = srv.request_log.count("/api/tasks")
            self._eval(cdp, "document.querySelector('[data-testid=\"mcb-refresh-btn\"]').click()")
            self._wait_until(
                cdp,
                "Boolean(document.body && document.body.innerText.includes('合成相册备份二'))",
            )
            self.assertGreater(srv.request_log.count("/api/tasks"), tasks_calls_before)

            # Tasks updated, but accounts 503 error MUST remain visible
            after_tasks_refresh = self._snapshot_dom(cdp)
            self.assertTrue(after_tasks_refresh["hasErrorBanner"])
            self.assertIn("Synthetic accounts 503", after_tasks_refresh["errorBannerText"])
            self.assertIn("合成相册备份二", after_tasks_refresh["bodyText"])

            # 5. Cross-tab retry from tasks tab calls /api/state and clears accounts error
            srv.state_status = 200
            srv.accounts_status = 200
            state_calls_before = srv.request_log.count("/api/state")
            self._eval(cdp, "document.querySelector('[data-testid=\"mcb-error-retry-btn\"]').click()")
            self._wait_until(cdp, "!document.querySelector('[data-testid=\"mcb-error-banner\"]')")
            self.assertGreater(srv.request_log.count("/api/state"), state_calls_before)

            recovered = self._snapshot_dom(cdp)
            self.assertFalse(recovered["hasErrorBanner"])
            self.assertEqual(len(recovered["alerts"]), 0)
            self.assertIn("合成相册备份二", recovered["bodyText"])

        self._with_env(run)


if __name__ == "__main__":
    unittest.main()
