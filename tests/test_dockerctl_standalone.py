"""Unit tests for standalone single-container wizard, live resource limits, and JSON config export."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

_DOCKERCTL_RUNTIME_DIR = str(Path(__file__).resolve().parents[1] / "adapters" / "dockerctl" / "runtime")
if _DOCKERCTL_RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _DOCKERCTL_RUNTIME_DIR)

from backend.standalone_ops import StandaloneContainerController  # noqa: E402
from hub.security import SecurityBoundaryError  # noqa: E402
from hub.services import dockerctl_service  # noqa: E402
from hub.services.docker_container_upgrade import DockerEngineApiError  # noqa: E402
from hub.services.dockerctl_service import DockerCtlBackend  # noqa: E402
from tests.test_dockerctl_backend import (  # noqa: E402
    DockerCtlBackendTest,
    _approve_host_privilege,
)


def _make_standalone_backend(**kwargs: Any) -> DockerCtlBackend:
    kwargs.setdefault("standalone_factory", StandaloneContainerController)
    return DockerCtlBackend(**kwargs)


class DockerCtlStandaloneTest(unittest.TestCase):
    """Tests for standalone container limits, config export, create, and safe recreate."""

    _build_fake_engine = staticmethod(DockerCtlBackendTest._build_fake_engine)

    def test_list_containers_parses_cpu_and_memory_limits(self) -> None:
        ps_row = json.dumps(
            {
                "ID": "aaa111222333",
                "Names": "jellyfin-hw",
                "Image": "jellyfin/jellyfin:10.9.11",
                "State": "running",
                "Status": "Up 2 hours",
                "Ports": "0.0.0.0:8096->8096/tcp",
            }
        )
        inspect_row = json.dumps(
            {
                "id": "aaa111222333",
                "name": "/jellyfin-hw",
                "restartPolicy": "unless-stopped",
                "labels": {},
                "nanoCpus": 2_500_000_000,
                "memory": 1_073_741_824,
            }
        )
        stats_row = json.dumps({"Name": "jellyfin-hw", "CPUPerc": "12.5%", "MemUsage": "320MiB / 1GiB"})

        def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            if argv[1:3] == ["ps", "-a"]:
                return 0, ps_row + "\n", ""
            if "inspect" in argv:
                return 0, inspect_row + "\n", ""
            if argv[1] == "stats":
                return 0, stats_row + "\n", ""
            return 0, "", ""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dk = _make_standalone_backend(
                state_dir=root / "st",
                compose_dir=root / "cmp",
                compose_bin_dir=root / "bin",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
                cmd_runner=runner,
            )
            items = dk.list_containers()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["cpuLimitCores"], 2.5)
            self.assertEqual(items[0]["memoryLimitBytes"], 1_073_741_824)

    def test_update_container_resources_and_guards(self) -> None:
        recorded_cmds: list[list[str]] = []

        def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
            recorded_cmds.append(list(argv))
            if "inspect" in argv and "{{.Name}}" in argv:
                target = argv[-1]
                return 0, f"/{target}\n", ""
            if argv[1:3] == ["ps", "-a"]:
                return 0, "", ""
            if argv[1] == "stats":
                return 0, "", ""
            return 0, "", ""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dk = _make_standalone_backend(
                state_dir=root / "st",
                compose_dir=root / "cmp",
                compose_bin_dir=root / "bin",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
                cmd_runner=runner,
            )

            # Protected container miot_central blocked with 403
            with self.assertRaises(SecurityBoundaryError) as ctx_prot:
                dk.update_container_resources(
                    container_id="miot_central", cpu_limit_cores=2, memory_limit_bytes=512 * 1024 * 1024
                )
            self.assertEqual((ctx_prot.exception.status, ctx_prot.exception.code), (403, "PROTECTED_CONTAINER"))

            # Invalid bounds rejected with 400
            for bad_cpu, bad_mem in (
                (-1, 0),
                (0.01, 0),
                (256, 0),
                (0, 8 * 1024 * 1024),
                (0, 2 * 1024**4),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_bad:
                    dk.update_container_resources(
                        container_id="jellyfin-hw", cpu_limit_cores=bad_cpu, memory_limit_bytes=bad_mem
                    )
                self.assertEqual((ctx_bad.exception.status, ctx_bad.exception.code), (400, "INVALID_RESOURCE_LIMIT"))

            # Valid live update calls fixed-arg docker update --cpus --memory --memory-swap
            recorded_cmds.clear()
            res = dk.update_container_resources(
                container_id="jellyfin-hw", cpu_limit_cores=1.5, memory_limit_bytes=512 * 1024 * 1024
            )
            self.assertEqual(res["cpuLimitCores"], 1.5)
            self.assertEqual(res["memoryLimitBytes"], 512 * 1024 * 1024)
            update_cmds = [c for c in recorded_cmds if len(c) > 2 and c[1] == "update"]
            self.assertEqual(len(update_cmds), 1)
            self.assertEqual(
                update_cmds[0],
                [
                    "/data/docker/docker",
                    "update",
                    "--cpus=1.5",
                    f"--memory={512 * 1024 * 1024}",
                    f"--memory-swap={512 * 1024 * 1024}",
                    "jellyfin-hw",
                ],
            )

            # Clear limits with 0
            recorded_cmds.clear()
            res_clear = dk.update_container_resources(
                container_id="jellyfin-hw", cpu_limit_cores=0, memory_limit_bytes=0
            )
            self.assertEqual((res_clear["cpuLimitCores"], res_clear["memoryLimitBytes"]), (0, 0))
            clear_cmds = [c for c in recorded_cmds if len(c) > 2 and c[1] == "update"]
            self.assertEqual(
                clear_cmds[0],
                [
                    "/data/docker/docker",
                    "update",
                    "--cpus=0",
                    "--memory=0",
                    "--memory-swap=0",
                    "jellyfin-hw",
                ],
            )

    def test_create_standalone_container_and_isolation_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_dir = pool_mount / "u10001" / "data" / "app"
            data_dir.mkdir(parents=True)
            logical_data_dir = "/nas/pool0/u10001/data/app"
            fake_engine = self._build_fake_engine(
                containers={},
                images={"nginx:alpine": {"Id": "sha256:nginx1", "Config": {"Env": []}}},
            )

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if argv[1:3] == ["ps", "-a"] or argv[1] == "stats":
                    return 0, "", ""
                return 0, "", ""

            dk = _make_standalone_backend(
                state_dir=root / "st",
                compose_dir=root / "cmp",
                compose_bin_dir=root / "bin",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                engine_client=fake_engine,
                host_privilege_euid_getter=lambda: 0,
            )

            # Protected container name blocked
            with self.assertRaises(SecurityBoundaryError) as ctx_miot:
                dk.create_standalone_container(name="miot_central", image="nginx:alpine")
            self.assertEqual((ctx_miot.exception.status, ctx_miot.exception.code), (403, "PROTECTED_CONTAINER"))

            # Protected host paths blocked even in ENABLED host privilege mode
            _approve_host_privilege(dk.host_privilege)
            for bad_src in ("/data/docker/volumes", "/nas/pool0/u10001/bak/secret"):
                with self.assertRaises(SecurityBoundaryError) as ctx_path:
                    dk.create_standalone_container(
                        name="bad-mount-app",
                        image="nginx:alpine",
                        mounts=[{"type": "bind", "source": bad_src, "target": "/data"}],
                        confirm_host_privilege=True,
                    )
                self.assertEqual(
                    (ctx_path.exception.status, ctx_path.exception.code),
                    (403, "PROTECTED_HOST_PATH_DENIED"),
                )

            # Revoke to normal mode: privileged, host network, devices, out-of-pool bind all blocked
            dk.host_privilege.revoke_cli()
            for kwargs, expected_code in (
                ({"name": "p1", "image": "nginx:alpine", "privileged": True}, "PRIVILEGED_CONTAINER_DENIED"),
                ({"name": "p2", "image": "nginx:alpine", "network": "host"}, "HOST_NETWORK_DENIED"),
                ({"name": "p3", "image": "nginx:alpine", "devices": ["/dev/dri:/dev/dri"]}, "DEVICE_PASSTHROUGH_DENIED"),
                (
                    {
                        "name": "p4",
                        "image": "nginx:alpine",
                        "mounts": [{"type": "bind", "source": "/etc/hosts", "target": "/mnt/hosts"}],
                    },
                    "SYSTEM_MOUNT_DENIED",
                ),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_norm:
                    dk.create_standalone_container(**kwargs)
                self.assertEqual((ctx_norm.exception.status, ctx_norm.exception.code), (403, expected_code))

            # Normal create with allowed data pool mount, ports, env, and limits succeeds
            created = dk.create_standalone_container(
                name="web-demo",
                image="nginx:alpine",
                restart_policy="unless-stopped",
                network="bridge",
                ports=[{"hostPort": 8088, "containerPort": 80, "protocol": "tcp"}],
                mounts=[{"type": "bind", "source": logical_data_dir, "target": "/usr/share/nginx/html", "readOnly": True}],
                env=[{"key": "TZ", "value": "Asia/Shanghai"}],
                cpu_limit_cores=1.5,
                memory_limit_bytes=256 * 1024 * 1024,
                start=True,
            )
            self.assertEqual(created["name"], "web-demo")
            self.assertTrue(created["started"])
            create_calls = [arg for op, arg in fake_engine.calls if op == "create_container"]
            self.assertEqual(len(create_calls), 1)
            _, create_body = create_calls[0]
            self.assertEqual(create_body["HostConfig"]["NanoCpus"], 1_500_000_000)
            self.assertEqual(create_body["HostConfig"]["Memory"], 256 * 1024 * 1024)
            self.assertEqual(
                create_body["HostConfig"]["Mounts"],
                [
                    {
                        "Type": "bind",
                        "Source": str(data_dir),
                        "Target": "/usr/share/nginx/html",
                        "ReadOnly": True,
                        "BindOptions": {"CreateMountpoint": False},
                    }
                ],
            )

            # In ENABLED host privilege mode, privileged create first returns 409 then succeeds with confirm_host_privilege=True
            _approve_host_privilege(dk.host_privilege)
            with self.assertRaises(dockerctl_service.HostPrivilegeConfirmationRequired) as ctx_hp:
                dk.create_standalone_container(name="priv-demo", image="nginx:alpine", privileged=True)
            self.assertEqual(ctx_hp.exception.action_kind, "container_create")

            priv_ok = dk.create_standalone_container(
                name="priv-demo", image="nginx:alpine", privileged=True, confirm_host_privilege=True
            )
            self.assertEqual(priv_ok["name"], "priv-demo")

            # Start failure after creation removes newly created container (v=0)
            orig_start = fake_engine.start_container

            def fail_start(cid: str) -> None:
                raise DockerEngineApiError(500, "port already allocated", f"/containers/{cid}/start")

            fake_engine.start_container = fail_start
            try:
                with self.assertRaises(SecurityBoundaryError) as ctx_start_fail:
                    dk.create_standalone_container(name="start-fail-demo", image="nginx:alpine", start=True)
                self.assertEqual(ctx_start_fail.exception.code, "CONTAINER_START_FAILED")
                remove_calls = [arg for op, arg in fake_engine.calls if op == "remove_container"]
                self.assertEqual(len(remove_calls), 1)
            finally:
                fake_engine.start_container = orig_start

    def test_get_container_config_export_and_scope_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_engine = self._build_fake_engine(
                containers={
                    "cid-standalone": {
                        "Id": "cid-standalone",
                        "Name": "/my-nginx",
                        "Image": "sha256:img1",
                        "Config": {
                            "Image": "nginx:alpine",
                            "Env": ["TZ=Asia/Shanghai"],
                            "Labels": {},
                            "Hostname": "ephemeral-host-123",
                        },
                        "HostConfig": {
                            "RestartPolicy": {"Name": "unless-stopped"},
                            "NetworkMode": "bridge",
                            "PortBindings": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}]},
                            "Binds": ["/nas/pool0/u10001/data/web:/usr/share/nginx/html:ro"],
                            "NanoCpus": 2_000_000_000,
                            "Memory": 512 * 1024 * 1024,
                            "Privileged": False,
                            "Devices": [],
                        },
                        "NetworkSettings": {"Networks": {"bridge": {"IPAddress": "172.17.0.2"}}},
                        "State": {"Running": True, "Status": "running"},
                    },
                    "cid-miot": {
                        "Id": "cid-miot",
                        "Name": "/miot_central",
                        "Config": {"Image": "miot:1", "Labels": {}},
                        "HostConfig": {},
                        "State": {"Running": True},
                    },
                    "cid-hub": {
                        "Id": "cid-hub",
                        "Name": "/plugin-managed",
                        "Config": {"Image": "hub:1", "Labels": {"com.xiaomi-nas-plugin-hub.managed": "true"}},
                        "HostConfig": {},
                        "State": {"Running": True},
                    },
                    "cid-compose": {
                        "Id": "cid-compose",
                        "Name": "/stack-web",
                        "Config": {"Image": "nginx:alpine", "Labels": {"com.docker.compose.project": "media"}},
                        "HostConfig": {},
                        "State": {"Running": True},
                    },
                },
                images={},
            )
            dk = _make_standalone_backend(
                state_dir=root / "st",
                compose_dir=root / "cmp",
                compose_bin_dir=root / "bin",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
                engine_client=fake_engine,
            )

            # Scope guards
            for cid, exp_status, exp_code in (
                ("cid-miot", 403, "PROTECTED_CONTAINER"),
                ("cid-hub", 403, "MANAGED_PLUGIN_CONTAINER"),
                ("cid-compose", 409, "COMPOSE_CONTAINER_UNSUPPORTED"),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx:
                    dk.get_container_config(container_id=cid)
                self.assertEqual((ctx.exception.status, ctx.exception.code), (exp_status, exp_code))

            # Standalone export excludes runtime IDs / IP / daemon metadata
            exported = dk.get_container_config(container_id="cid-standalone")
            self.assertEqual(exported["containerName"], "my-nginx")
            cfg = exported["config"]
            self.assertEqual(cfg["kind"], "dockerctl.container-config")
            self.assertEqual(cfg["name"], "my-nginx")
            self.assertEqual(cfg["image"], "nginx:alpine")
            self.assertEqual(cfg["cpuLimitCores"], 2.0)
            self.assertEqual(cfg["memoryLimitBytes"], 512 * 1024 * 1024)
            self.assertEqual(cfg["ports"], [{"hostPort": 8080, "containerPort": 80, "protocol": "tcp"}])
            self.assertEqual(
                cfg["mounts"],
                [{"type": "bind", "source": "/nas/pool0/u10001/data/web", "target": "/usr/share/nginx/html", "readOnly": True}],
            )
            self.assertNotIn("Id", cfg)
            self.assertNotIn("Hostname", cfg)
            self.assertNotIn("NetworkSettings", cfg)

    def test_recreate_standalone_container_success_and_v0_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_dir = pool_mount / "u10001" / "data" / "app"
            data_dir.mkdir(parents=True)

            base_containers = {
                "cid-orig": {
                    "Id": "cid-orig",
                    "Name": "/my-app",
                    "Image": "sha256:app1",
                    "Config": {"Image": "nginx:1.25", "Env": ["A=1"], "Labels": {}},
                    "HostConfig": {
                        "RestartPolicy": {"Name": "unless-stopped"},
                        "NetworkMode": "bridge",
                        "NanoCpus": 1_000_000_000,
                        "Memory": 256 * 1024 * 1024,
                    },
                    "NetworkSettings": {"Networks": {"bridge": {}}},
                    "State": {"Running": True, "Status": "running"},
                    "RestartCount": 0,
                },
                "cid-compose": {
                    "Id": "cid-compose",
                    "Name": "/stack-app",
                    "Config": {"Image": "nginx:1.25", "Labels": {"com.docker.compose.project": "demo"}},
                    "HostConfig": {},
                    "State": {"Running": True},
                },
            }

            def runner(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                if argv[1:3] == ["ps", "-a"] or argv[1] == "stats":
                    return 0, "", ""
                return 0, "", ""

            # 1) Happy-path recreate + scope guard
            engine_ok = self._build_fake_engine(
                containers=base_containers,
                images={"nginx:1.27": {"Id": "sha256:app2", "Config": {}}},
            )
            dk_ok = _make_standalone_backend(
                state_dir=root / "st1",
                compose_dir=root / "cmp1",
                compose_bin_dir=root / "bin1",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                engine_client=engine_ok,
                no_healthcheck_stability_sec=0.01,
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_comp:
                dk_ok.recreate_standalone_container(container_id="cid-compose", image="nginx:1.27")
            self.assertEqual((ctx_comp.exception.status, ctx_comp.exception.code), (409, "COMPOSE_CONTAINER_UNSUPPORTED"))

            res_ok = dk_ok.recreate_standalone_container(
                container_id="cid-orig",
                image="nginx:1.27",
                restart_policy="always",
                cpu_limit_cores=2,
                memory_limit_bytes=512 * 1024 * 1024,
                mounts=[{"type": "bind", "source": "/nas/pool0/u10001/data/app", "target": "/data"}],
            )
            self.assertEqual(res_ok["containerName"], "my-app")
            self.assertEqual(res_ok["oldContainerId"], "cid-orig")
            self.assertTrue(res_ok["recreated"])
            self.assertNotIn("cid-orig", engine_ok.containers)

            # 2) Rollback on start/stability failure restores backup container and removes failed new container with v=0
            engine_fail = self._build_fake_engine(
                containers=base_containers,
                images={"nginx:broken": {"Id": "sha256:broken", "Config": {}}},
                health_sequence=[{"Running": False, "Status": "exited", "ExitCode": 1}],
            )
            dk_fail = _make_standalone_backend(
                state_dir=root / "st2",
                compose_dir=root / "cmp2",
                compose_bin_dir=root / "bin2",
                pool_mount=pool_mount,
                owner_id="u10001",
                cmd_runner=runner,
                engine_client=engine_fail,
                no_healthcheck_stability_sec=0.05,
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_rb:
                dk_fail.recreate_standalone_container(container_id="cid-orig", image="nginx:broken")
            self.assertEqual((ctx_rb.exception.status, ctx_rb.exception.code), (502, "CONTAINER_RECREATE_ROLLED_BACK"))
            # Original container restored with original name and running state
            self.assertIn("cid-orig", engine_fail.containers)
            self.assertEqual(engine_fail.containers["cid-orig"]["Name"], "/my-app")
            self.assertTrue(engine_fail.containers["cid-orig"]["State"]["Running"])

    def test_runtime_server_wires_standalone_controller(self) -> None:
        import importlib.util

        server_path = Path(__file__).resolve().parents[1] / "adapters" / "dockerctl" / "runtime" / "server.py"
        spec = importlib.util.spec_from_file_location("dockerctl_runtime_server_test", server_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertIs(mod.StandaloneContainerController, StandaloneContainerController)


if __name__ == "__main__":
    unittest.main()
