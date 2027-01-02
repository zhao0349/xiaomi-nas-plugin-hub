"""Shared test helpers and fixtures for Docker Console backend tests."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from adapters.dockerctl.runtime.xmhub_dockerctl.cli_errors import HostPrivilegeStore
from adapters.dockerctl.runtime.xmhub_dockerctl.http_server import run_dockerctl_cli

import copy
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
from pathlib import Path
from typing import Any

from adapters.dockerctl.runtime.xmhub_dockerctl import (
    DockerCtlBackend,
    DockerCtlHTTPServer,
    cli_errors,
    http_server,
)
from adapters.dockerctl.runtime.xmhub_dockerctl.upgrade_engine import (
    DockerEngineApiError,
    DockerEngineClient,
)
from hub.notification_reporter import HubNotificationReporter
from hub.security import SecurityBoundaryError

def _bootstrap_http_tokens(port: int) -> dict[str, str]:
    base = f"http://127.0.0.1:{port}/plugin/u10001/dockerctl"
    idx_req = urllib.request.Request(
        f"{base}/index.html",
        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
    )
    with _NO_PROXY_OPEN(idx_req, timeout=5) as r_idx:
        html = r_idx.read().decode("utf-8")
    return {
        "base": base,
        "csrf": html.split('name="csrf" content="')[1].split('"')[0],
        "sess": html.split('name="sess" content="')[1].split('"')[0],
    }


def _http_get_json(url: str, hdrs: dict[str, str]) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, headers=dict(hdrs), method="GET")
    try:
        with _NO_PROXY_OPEN(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


def _http_post_json(url: str, payload: dict[str, Any], hdrs: dict[str, str]) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **hdrs},
        method="POST",
    )
    try:
        with _NO_PROXY_OPEN(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


def _approve_host_privilege(store: HostPrivilegeStore, *, ttl_hours: int | None = None) -> dict[str, Any]:
    pending = store.request_cli()
    return store.approve_cli(pending["pendingCode"], ttl_hours=ttl_hours)


def _host_privilege_cli(state_dir: Path, *args: str, uid: int = 0) -> tuple[int, dict[str, Any]]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        rc = run_dockerctl_cli(["host-privilege", "--state-dir", str(state_dir), *args], _euid_getter=lambda: uid)
    return rc, json.loads((stderr if rc else stdout).getvalue())



class DockerCtlTestMixin:
    def _make_backend(self, **kwargs: Any) -> DockerCtlBackend:
        # Only the dedicated notification test supplies an active reporter.
        reporter = kwargs.get("notification_reporter")
        if reporter is None:
            reporter = HubNotificationReporter("dockerctl", "Docker 控制台", enabled=False)
            kwargs["notification_reporter"] = reporter
        self.addCleanup(reporter.close, 2.0)
        backend = DockerCtlBackend(**kwargs)
        self.addCleanup(backend.close)
        return backend

    @staticmethod
    def _capture_deploy(dk: DockerCtlBackend, name: str, yml: str, errs: list[Exception] | None = None) -> None:
        try:
            dk.deploy_compose_stack(stack_name=name, yaml_text=yml)
        except Exception as exc:
            if errs is not None:
                errs.append(exc)

    @staticmethod
    def _build_fake_engine(
        containers: dict[str, dict[str, Any]],
        images: dict[str, dict[str, Any]],
        *,
        health_sequence: list[dict[str, Any]] | None = None,
        fail_create_with: DockerEngineApiError | None = None,
        fail_connect_with: DockerEngineApiError | None = None,
    ) -> Any:
        import copy as _copy

        class _FakeEngine(DockerEngineClient):
            def __init__(self) -> None:
                super().__init__(socket_path="/fake/docker.sock")
                self.containers: dict[str, dict[str, Any]] = {
                    cid: _copy.deepcopy(data) for cid, data in containers.items()
                }
                self.images: dict[str, dict[str, Any]] = {
                    ref: _copy.deepcopy(data) for ref, data in images.items()
                }
                self.calls: list[tuple[str, Any]] = []
                self.health_sequence = list(health_sequence or [])
                self.fail_create_with = fail_create_with
                self.fail_connect_with = fail_connect_with
                self._seq = 0

            def _find_container(self, ref: str) -> dict[str, Any]:
                cleaned = ref.strip().lstrip("/")
                if cleaned in self.containers:
                    return self.containers[cleaned]
                for cid, data in self.containers.items():
                    name = str(data.get("Name") or "").lstrip("/")
                    if cleaned == name or cid.startswith(cleaned):
                        return data
                raise DockerEngineApiError(404, f"No such container: {ref}", f"/containers/{ref}/json")

            def inspect_container(self, ref: str) -> dict[str, Any]:
                c = self._find_container(ref)
                if (
                    self.health_sequence
                    and c.get("_created_for_upgrade")
                    and (c.get("State") or {}).get("Running")
                ):
                    nxt = _copy.deepcopy(self.health_sequence.pop(0))
                    if "RestartCount" in nxt:
                        c["RestartCount"] = nxt.pop("RestartCount")
                    c["State"] = nxt
                self.calls.append(("inspect_container", ref))
                return _copy.deepcopy(c)

            def inspect_image(self, ref: str) -> dict[str, Any]:
                self.calls.append(("inspect_image", ref))
                if ref in self.images:
                    return _copy.deepcopy(self.images[ref])
                for img in self.images.values():
                    if img.get("Id") == ref:
                        return _copy.deepcopy(img)
                raise DockerEngineApiError(404, f"No such image: {ref}", f"/images/{ref}/json")

            def stop_container(self, cid: str, timeout_sec: int = 15) -> None:
                self.calls.append(("stop_container", cid))
                c = self._find_container(cid)
                c.setdefault("State", {})["Running"] = False
                c["State"]["Status"] = "exited"

            def rename_container(self, cid: str, new_name: str) -> None:
                self.calls.append(("rename_container", (cid, new_name)))
                c = self._find_container(cid)
                clean_new = new_name.strip().lstrip("/")
                for other_id, other in self.containers.items():
                    if other_id != c["Id"] and str(other.get("Name") or "").lstrip("/") == clean_new:
                        raise DockerEngineApiError(409, f"Conflict. The container name \"/{clean_new}\" is already in use", "/containers/rename")
                c["Name"] = f"/{clean_new}"

            def create_container(self, name: str, body: dict[str, Any]) -> str:
                self.calls.append(("create_container", (name, _copy.deepcopy(body))))
                if self.fail_create_with is not None:
                    raise self.fail_create_with
                clean_name = name.strip().lstrip("/")
                for other in self.containers.values():
                    if str(other.get("Name") or "").lstrip("/") == clean_name:
                        raise DockerEngineApiError(409, f"Conflict. The container name \"/{clean_name}\" is already in use", "/containers/create")
                self._seq += 1
                new_id = f"{self._seq:064x}"
                img_data = self.images.get(body["Image"])
                img_id = (img_data or {}).get("Id", "sha256:newdefault")
                img_cfg = _copy.deepcopy((img_data or {}).get("Config") or {})
                merged_cfg = {**img_cfg, **{k: v for k, v in body.items() if k not in ("HostConfig", "NetworkingConfig")}}
                if "Labels" in body or "Labels" in img_cfg:
                    merged_cfg["Labels"] = {**(img_cfg.get("Labels") or {}), **(body.get("Labels") or {})}
                if "Healthcheck" in body:
                    merged_cfg["Healthcheck"] = _copy.deepcopy(body["Healthcheck"])
                networks: dict[str, Any] = {}
                endpoints = ((body.get("NetworkingConfig") or {}).get("EndpointsConfig") or {})
                for net_name, ep_cfg in endpoints.items():
                    networks[net_name] = {**_copy.deepcopy(ep_cfg), "NetworkID": f"net-{net_name}"}
                self.containers[new_id] = {
                    "Id": new_id,
                    "Name": f"/{clean_name}",
                    "Image": img_id,
                    "RestartCount": 0,
                    "Config": merged_cfg,
                    "HostConfig": _copy.deepcopy(body.get("HostConfig") or {}),
                    "NetworkSettings": {"Networks": networks},
                    "State": {"Running": False, "Status": "created", "Restarting": False, "Dead": False, "OOMKilled": False, "ExitCode": 0},
                    "_created_for_upgrade": True,
                }
                return new_id

            def connect_network(self, network: str, container_id: str, endpoint_config: dict[str, Any]) -> None:
                self.calls.append(("connect_network", (network, container_id, _copy.deepcopy(endpoint_config))))
                if self.fail_connect_with is not None:
                    raise self.fail_connect_with
                c = self._find_container(container_id)
                c.setdefault("NetworkSettings", {}).setdefault("Networks", {})[network] = {
                    **_copy.deepcopy(endpoint_config),
                    "NetworkID": f"net-{network}",
                }

            def start_container(self, cid: str) -> None:
                self.calls.append(("start_container", cid))
                c = self._find_container(cid)
                has_hc = bool(((c.get("Config") or {}).get("Healthcheck") or {}).get("Test"))
                state: dict[str, Any] = {
                    "Running": True,
                    "Status": "running",
                    "Restarting": False,
                    "Dead": False,
                    "OOMKilled": False,
                    "RestartCount": 0,
                    "ExitCode": 0,
                }
                if has_hc:
                    state["Health"] = {"Status": "starting"}
                c["State"] = state

            def remove_container(self, cid: str, *, force: bool = True) -> None:
                self.calls.append(("remove_container", (cid, force, "v=0")))
                c = self._find_container(cid)
                self.containers.pop(c["Id"], None)

        return _FakeEngine()
