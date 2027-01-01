"""Tests for the declarative manifest contract, v1.6.1 compatibility, and third-party security boundaries."""

from __future__ import annotations

import argparse
import copy
import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from pathlib import Path

from hub import diagnostics as diag_mod
from hub import diagnostics_v2 as diag_v2
from hub import log_utils
from hub import native_entry
from hub.installer import HubInstaller
from hub.manifest import (
    DECLARATIVE_MANIFEST_KEYS,
    LEGACY_V16_MANIFEST_FALLBACKS,
    MANIFEST_FORMAT_COMPAT,
    MANIFEST_FORMAT_DECLARATIVE,
    RESERVED_FIRST_PARTY_PROJECTION_IDS,
    RESERVED_FIRST_PARTY_PROJECTION_KEYS,
    RESERVED_FIRST_PARTY_SOCKETS,
    RESERVED_FIRST_PARTY_UNITS,
    is_legacy_v16_compatible_manifest,
    load_verified_catalog,
    resolve_manifest_bridge,
    resolve_manifest_diagnostics,
    resolve_manifest_lan_routing,
    resolve_manifest_lifecycle,
    resolve_manifest_logging,
    validate_legacy_v16_manifest_keys,
    validate_manifest,
)
from hub.market_sources import MarketSources, OFFICIAL
from hub.mirror_transport import GITHUB_RAW_CATALOG, GITHUB_RAW_CATALOG_V2
from hub.signing import SignatureError, sign_detached
from scripts import actions_release, build_catalog, prepare_catalog_branch, verify_release
from tests._helpers import REPO_ROOT, build_sample_catalog

FIRST_PARTY_IDS = tuple(LEGACY_V16_MANIFEST_FALLBACKS.keys())


def _base_extension_manifest(plugin_id: str = "thirdpartyapp", plugin_num: int = 20001) -> dict:
    return {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": "Third Party App",
        "version": "1.0.0",
        "pluginId": plugin_num,
        "port": 19001,
        "paths": {
            "releaseRoot": f"/data/plugin/{plugin_id}",
            "uiKey": plugin_id,
            "iconName": f"{plugin_id}.icon",
        },
        "service": f"xmhub-{plugin_id}.service",
        "nginx": f"xmhub-{plugin_id}.conf",
        "healthPath": "/healthz",
        "entry": {"type": "unix-http"},
        "extension": {
            "author": "Community Author",
            "source": "https://example.com/thirdpartyapp",
            "license": "MIT",
            "minHubVersion": "1.6.0",
            "architecture": "any",
        },
        "registry": {"frontend": {"desc": "Third party extension"}, "info": {}},
    }


def _base_first_party_manifest(plugin_id: str = "newfirstparty", plugin_num: int = 12001) -> dict:
    return {
        "schemaVersion": 1,
        "id": plugin_id,
        "name": "New First Party",
        "version": "1.0.0",
        "pluginId": plugin_num,
        "port": 18201,
        "paths": {
            "releaseRoot": f"/data/plugin/{plugin_id}",
            "uiKey": plugin_id,
            "iconName": f"{plugin_id}.icon",
        },
        "service": f"xiaomi-{plugin_id}.service",
        "nginx": f"xiaomi-{plugin_id}.conf",
        "healthPath": "/healthz",
        "firstPartySocketBridge": True,
        "registry": {"frontend": {"desc": "Declarative first party"}, "info": {}},
    }


def _spec_to_manifest(spec: dict) -> dict:
    manifest = {
        "schemaVersion": 1,
        "id": spec["id"],
        "name": spec["name"],
        "version": spec["version"],
        "pluginId": spec["pluginId"],
        "port": spec["port"],
        "paths": {
            "releaseRoot": spec["releaseRoot"],
            "uiKey": spec["uiKey"],
            "iconName": spec["iconName"],
        },
        "service": spec["service"],
        "nginx": spec["nginx"],
        "healthPath": spec["healthPath"],
        "registry": spec["registry"],
    }
    for key in (
        "firstPartySocketBridge",
        "category",
        "summary",
        "entry",
        "extension",
        "dataVersion",
        "minDataVersion",
        "bridge",
        "lanRouting",
        "lifecycle",
        "diagnostics",
        "logging",
    ):
        if key in spec:
            manifest[key] = copy.deepcopy(spec[key])
    return manifest


class DeclarativeManifestContractTest(unittest.TestCase):
    def test_all_eleven_first_party_specs_declare_valid_metadata_matching_v16_contract(self) -> None:
        self.assertEqual(len(FIRST_PARTY_IDS), 11)
        for pid in FIRST_PARTY_IDS:
            with self.subTest(plugin_id=pid):
                spec_path = REPO_ROOT / "adapters" / pid / "spec.json"
                spec = json.loads(spec_path.read_text(encoding="utf-8"))
                for required_section in ("bridge", "lifecycle", "diagnostics", "logging"):
                    self.assertIn(required_section, spec, f"{pid} missing {required_section}")
                declarative_manifest = validate_manifest(_spec_to_manifest(spec), for_install=True)

                # Strip declarative sections to simulate an already-installed v1.6.1 manifest.
                legacy_manifest = copy.deepcopy(declarative_manifest)
                for key in ("bridge", "lanRouting", "lifecycle", "diagnostics", "logging"):
                    legacy_manifest.pop(key, None)
                validate_manifest(legacy_manifest, for_install=False)

                self.assertEqual(
                    resolve_manifest_bridge(declarative_manifest, app_id=pid),
                    resolve_manifest_bridge(legacy_manifest, app_id=pid),
                )
                self.assertEqual(
                    resolve_manifest_lan_routing(declarative_manifest, app_id=pid),
                    resolve_manifest_lan_routing(legacy_manifest, app_id=pid),
                )
                self.assertEqual(
                    resolve_manifest_lifecycle(declarative_manifest, plugin_id=pid),
                    resolve_manifest_lifecycle(legacy_manifest, plugin_id=pid),
                )
                self.assertEqual(
                    resolve_manifest_diagnostics(declarative_manifest, plugin_id=pid),
                    resolve_manifest_diagnostics(legacy_manifest, plugin_id=pid),
                )
                self.assertEqual(
                    resolve_manifest_logging(declarative_manifest, plugin_id=pid),
                    resolve_manifest_logging(legacy_manifest, plugin_id=pid),
                )

    def test_hub_server_has_no_hardcoded_plugin_routing_branches(self) -> None:
        server_src = (REPO_ROOT / "hub/server.py").read_text(encoding="utf-8")
        for forbidden in ('app_id == "nvr"', 'app_id == "devicemanager"', 'app_id == "pcbackup"'):
            self.assertNotIn(forbidden, server_src)

    def test_log_utils_stays_stdlib_only_and_dynamic(self) -> None:
        self.assertEqual(
            set(log_utils.HUB_CORE_LOG_FILENAMES.keys()),
            {"hub", "hub-deploy", "hub-restore", "boot-restore", "hub-update"},
        )
        self.assertEqual(log_utils.persistent_log_filename("nvr"), "nvr.log")
        self.assertEqual(log_utils.persistent_log_filename("new-plugin"), "new-plugin.log")
        self.assertIsNone(log_utils.persistent_log_filename("../escape"))
        self.assertIsNone(log_utils.persistent_log_filename("BAD_ID"))
        # Verify hub/log_utils.py can still be imported completely standalone (as vendored into plugins).
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                (
                    "import importlib.util, sys; "
                    f"spec = importlib.util.spec_from_file_location('standalone_log_utils', {str(REPO_ROOT / 'hub/log_utils.py')!r}); "
                    "mod = importlib.util.module_from_spec(spec); "
                    "spec.loader.exec_module(mod); "
                    "assert mod.persistent_log_filename('demo') == 'demo.log'; "
                    "assert 'hub.manifest' not in sys.modules"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_new_declarative_first_party_manifest_works_without_static_table_entries(self) -> None:
        manifest = _base_first_party_manifest("sensorhub", 12010)
        manifest["bridge"] = {
            "socketPath": "/run/xiaomi-sensorhub/http.sock",
            "sessionHeader": "X-Sensorhub-Session",
            "sessionCookie": "xiaomi_sensorhub_session",
            "projectionKey": "xmhubsensorhub",
            "projectionId": 12010,
            "routeMaxBodyBytes": {"/api/upload": 4 * 1024 * 1024},
            "routeTimeouts": {"/api/long-task": 120},
            "extraQueryKeys": ["sensorId", "window"],
        }
        manifest["lanRouting"] = {
            "httpsRequiredPaths": ["/api/pairing"],
            "internalSocketBridges": [
                {
                    "publicPath": "/api/sensor/sample",
                    "upstreamPath": "/internal/sensor/sample",
                    "method": "GET",
                    "keyHeader": "X-Sensor-Key",
                    "keyFormat": "timestamp-hex64",
                    "errorCode": "SENSOR_TICKET_INVALID",
                    "allowedOrigins": ["null", "file://"],
                    "timeoutSeconds": 5,
                    "requireHttps": True,
                }
            ],
        }
        manifest["lifecycle"] = {
            "bootRestoreBefore": True,
            "cleanTargets": {
                "config": ["/data/backup/plugins/sensorhub/state"],
                "all": ["/data/backup/plugins/sensorhub/cache"],
            },
            "watermarkResetScope": "config",
        }
        manifest["diagnostics"] = {
            "unit": "xiaomi-sensorhub.service",
            "persistentLog": True,
        }
        manifest["logging"] = {"persistent": True}

        validated = validate_manifest(manifest, for_install=True)
        self.assertNotIn("sensorhub", LEGACY_V16_MANIFEST_FALLBACKS)
        self.assertEqual(native_entry.plugin_socket_path("sensorhub", validated), "/run/xiaomi-sensorhub/http.sock")
        self.assertEqual(native_entry.plugin_projection_key("sensorhub", validated), "xmhubsensorhub")
        bridge_cfg = resolve_manifest_bridge(validated, app_id="sensorhub")
        self.assertEqual(bridge_cfg["projectionId"], 12010)
        self.assertEqual(
            native_entry._sanitize_forwarded_query(
                "sensorId=42&window=60&token=secret", app_id="sensorhub", bridge_cfg=bridge_cfg
            ),
            "sensorId=42&window=60",
        )

        # Verify diagnostics v1 & v2 accept the declarative unit and persistent log.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "data/plugin/plugin-hub/state"
            logs_dir = root / "data/plugin/plugin-hub/logs"
            state_dir.mkdir(parents=True)
            logs_dir.mkdir(parents=True)
            (state_dir / "sensorhub.json").write_text(
                json.dumps({
                    "managed": True,
                    "userId": "u10001",
                    "signatureStatus": "official",
                    "manifest": validated,
                }),
                encoding="utf-8",
            )
            (logs_dir / "sensorhub.log").write_text(
                "2026-06-01T12:00:00Z [INFO] [sensorhub] event=ready ok=true\n",
                encoding="utf-8",
            )
            report = diag_mod.collect_diagnostics(
                root=root,
                plugin_id="sensorhub",
                include_logs=True,
                service_inspector=lambda u: {"activeState": "active", "unit": u},
                log_runner=lambda u, _w, _t: subprocess.CompletedProcess([], 0, "", ""),
            )
            pkg = report["plugins"]["packages"][0]
            self.assertEqual(pkg["serviceStatus"]["activeState"], "active")
            self.assertNotIn("allowed", pkg["serviceStatus"])
            self.assertEqual(report["logs"]["unitsQueried"], ["xiaomi-sensorhub.service"])
            self.assertEqual(report["logs"]["persistentFilesRead"], ["sensorhub.log"])

            targets, persistent = diag_v2._source_meta(
                {"logs": {"omittedUnits": []}},
                {"sensorhub": ({"signatureStatus": "official"}, validated)},
                "plugins",
            )
            self.assertEqual(targets, {"sensorhub": "xiaomi-sensorhub.service"})
            self.assertEqual(persistent, {"sensorhub": "sensorhub.log"})

    def test_verify_release_forbidden_names_include_declarative_adapter_entries(self) -> None:
        for expected in (
            "webdav-secrets.json",
            "webdav-frpc.token",
            "nvr-secrets.json",
            "mibee-nvr.yaml",
            "nvr.db",
            "qbittorrent-webui-credentials.json",
            "songloft.db",
            "cloudsync-state.json",
            "micloudbackup-state.json",
            "micloudbackup-secrets.json",
            "micloudbackup.db",
        ):
            self.assertIn(expected, verify_release.FORBIDDEN_NAMES)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_file = root / "adapters/custompkg/spec.json"
            spec_file.parent.mkdir(parents=True)
            spec_file.write_text(
                json.dumps({"id": "custompkg", "verification": {"forbiddenRuntimeFiles": ["custom-secret.db"]}}),
                encoding="utf-8",
            )
            (root / "custom-secret.db").write_text("leaked", encoding="utf-8")
            _, issues = verify_release._scan_source(root)
            self.assertIn(("custom-secret.db", "forbidden file name"), issues)

    def test_legacy_and_declarative_uninstall_cleanup_preserve_v161_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog, key, _ = build_sample_catalog(root / "source", plugin_id="demoapp")
            installer = HubInstaller(catalog, key, user_id="10001", root=root / "nas", execute_system=False)

            # Simulate an installed legacy v1.6.1 nvr manifest (no lifecycle/logging keys).
            nvr_spec = json.loads((REPO_ROOT / "adapters/nvr/spec.json").read_text(encoding="utf-8"))
            legacy_nvr = _spec_to_manifest(nvr_spec)
            for key_name in ("bridge", "lanRouting", "lifecycle", "diagnostics", "logging"):
                legacy_nvr.pop(key_name, None)

            self.assertEqual(
                resolve_manifest_lifecycle(legacy_nvr, plugin_id="nvr")["uninstallStateSuffixes"],
                (".media-epoch",),
            )
            self.assertEqual(
                resolve_manifest_lifecycle(legacy_nvr, plugin_id="nvr")["projectionEpochKey"],
                "nvrProjectionEpoch",
            )
            self.assertTrue(resolve_manifest_logging(legacy_nvr, plugin_id="nvr")["persistent"])

            # Verify dynamic boot-restore unit ordering includes a declarative bootRestoreBefore plugin.
            new_manifest = _base_first_party_manifest("sensorhub", 12010)
            new_manifest["lifecycle"] = {"bootRestoreBefore": True}
            installer.state_dir.mkdir(parents=True, exist_ok=True)
            (installer.state_dir / "sensorhub.json").write_text(
                json.dumps({"managed": True, "userId": "u10001", "manifest": new_manifest}),
                encoding="utf-8",
            )
            installer._deploy_hub_restore_runtime("op-test")
            restore_unit = (installer.root / "etc/systemd/system/xiaomi-plugin-hub-restore.service").read_text(encoding="utf-8")
            self.assertIn("xiaomi-sensorhub.service", restore_unit)

    def test_untrusted_extension_cannot_claim_reserved_resources_or_privileged_policies(self) -> None:
        # 1. Valid minimal extension manifest passes.
        valid_ext = _base_extension_manifest()
        validate_manifest(valid_ext, for_install=True)

        # 2. Cannot claim reserved first-party socket paths or foreign socket namespaces.
        for bad_socket in (next(iter(RESERVED_FIRST_PARTY_SOCKETS)), "/run/xmhub-other/http.sock"):
            m = _base_extension_manifest()
            m["bridge"] = {"socketPath": bad_socket}
            with self.subTest(bad_socket=bad_socket), self.assertRaises(SignatureError):
                validate_manifest(m, for_install=True)

        # 3. Cannot claim reserved or arbitrary systemd units at install time.
        for bad_unit in (next(iter(RESERVED_FIRST_PARTY_UNITS)), "sshd.service", "xmhub-other.service"):
            m = _base_extension_manifest()
            m["service"] = bad_unit
            with self.subTest(bad_unit=bad_unit), self.assertRaises(SignatureError):
                validate_manifest(m, for_install=True)

        # 4. Cannot declare legacy session headers/cookies, TLS header injection, or companion routes.
        for field, value in (
            ("sessionHeader", "X-Nvr-Session"),
            ("sessionCookie", "xiaomi_nvr_session"),
            ("injectEntryHeaders", {"entry": "X-Foo-Entry"}),
            ("injectLanTlsHeaders", True),
            ("partitionedSecureCookies", True),
            ("companionRoutes", ["POST /api/companion/exchange"]),
            ("companionAnonymousRoutes", ["POST /api/companion/exchange"]),
        ):
            m = _base_extension_manifest()
            m["bridge"] = {field: value}
            with self.subTest(bridge_field=field), self.assertRaises(SignatureError):
                validate_manifest(m, for_install=True)

        # 5. Cannot declare privileged lanRouting policies.
        for lan_cfg in (
            {"httpsRequiredPaths": ["/api/pairing"]},
            {"mediaRelay": {"pathPrefix": "/media/", "queryKeys": ["quality"]}},
            {
                "internalSocketBridges": [{
                    "publicPath": "/api/ups-monitor/sample",
                    "upstreamPath": "/internal/ups-monitor/sample",
                    "method": "GET",
                    "keyHeader": "X-UPS-Monitor-Key",
                    "keyFormat": "timestamp-hex64",
                    "errorCode": "UPS_TICKET_INVALID",
                    "allowedOrigins": ["null"],
                    "timeoutSeconds": 4,
                    "requireHttps": True,
                }]
            },
        ):
            m = _base_extension_manifest()
            m["lanRouting"] = lan_cfg
            with self.subTest(lan_cfg=list(lan_cfg)), self.assertRaises(SignatureError):
                validate_manifest(m, for_install=True)

        # 6. Cannot claim reserved projection keys or IDs.
        m_key = _base_extension_manifest()
        m_key["bridge"] = {"projectionKey": RESERVED_FIRST_PARTY_PROJECTION_KEYS["nvr"]}
        with self.assertRaises(SignatureError):
            validate_manifest(m_key, for_install=True)

        m_id = _base_extension_manifest()
        m_id["bridge"] = {"projectionId": RESERVED_FIRST_PARTY_PROJECTION_IDS["nvr"]}
        with self.assertRaises(SignatureError):
            validate_manifest(m_id, for_install=True)

        # 7. Cannot declare host or cross-plugin cleanTargets or privileged lifecycle hooks.
        for bad_path in (
            "/etc/systemd/system",
            "/data/plugin/plugin-hub",
            "/data/backup/plugins/nvr/state",
            "/data/backup/plugins/thirdpartyapp/../nvr/state",
        ):
            m = _base_extension_manifest()
            m["lifecycle"] = {"cleanTargets": {"config": [bad_path]}}
            with self.subTest(bad_path=bad_path), self.assertRaises(SignatureError):
                validate_manifest(m, for_install=True)

        for lc_field, lc_val in (
            ("engineContainer", "xiaomi-hub-motrix"),
            ("uninstallStateSuffixes", [".media-epoch"]),
            ("projectionEpochKey", "nvrProjectionEpoch"),
        ):
            m = _base_extension_manifest()
            m["lifecycle"] = {lc_field: lc_val}
            with self.subTest(lc_field=lc_field), self.assertRaises(SignatureError):
                validate_manifest(m, for_install=True)

        # 8. Cannot claim non-owned log filenames or diagnostic units.
        m_log = _base_extension_manifest()
        m_log["logging"] = {"persistent": True, "filename": "nvr.log"}
        with self.assertRaises(SignatureError):
            validate_manifest(m_log, for_install=True)

        m_diag = _base_extension_manifest()
        m_diag["diagnostics"] = {"unit": "xiaomi-nvr.service", "persistentLog": True}
        with self.assertRaises(SignatureError):
            validate_manifest(m_diag, for_install=True)

        # 9. Untrusted third-party extensions never get host-owned persistent logs even if declared.
        m_untrusted = _base_extension_manifest()
        m_untrusted["diagnostics"] = {"unit": "xmhub-thirdpartyapp.service", "persistentLog": True}
        m_untrusted["logging"] = {"persistent": True}
        validate_manifest(m_untrusted, for_install=True)
        self.assertFalse(
            resolve_manifest_diagnostics(
                m_untrusted, plugin_id="thirdpartyapp", signature_status="thirdParty"
            )["persistentLog"]
        )
        self.assertFalse(
            resolve_manifest_logging(
                m_untrusted, plugin_id="thirdpartyapp", signature_status="unsigned"
            )["persistent"]
        )

    def test_old_hub_v161_offline_compatibility_with_compat_and_declarative_catalogs(self) -> None:
        """Offline 'old Hub + new catalog' contract:
        - compat catalog (default / refs/heads/catalog) produces 11/11 bundles accepted by Hub v1.6.1 AND new Hub.
        - declarative catalog (refs/heads/catalog-v2) marks manifestFormat='declarative' before download/install,
          produces 11/11 bundles with declarative sections for new Hub, and is rejected fail-closed by compat channel.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root / "signing.pem"
            compat_dir = root / "catalog-compat"
            decl_dir = root / "catalog-declarative"

            compat_info = build_catalog.build_catalog(
                compat_dir,
                key,
                create_key=True,
                allow_missing_rclone=True,
                allow_missing_mibee_nvr=True,
                allow_missing_songloft=True,
                manifest_format=MANIFEST_FORMAT_COMPAT,
            )
            decl_info = build_catalog.build_catalog(
                decl_dir,
                key,
                create_key=False,
                allow_missing_rclone=True,
                allow_missing_mibee_nvr=True,
                allow_missing_songloft=True,
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
            )

            # 1. Compat catalog stays v1.6.1-compatible at catalog & bundle levels (11/11 pass).
            compat_catalog = compat_info["catalog"]
            self.assertNotIn("manifestFormat", compat_catalog)
            self.assertEqual(len(compat_catalog["packages"]), 11)
            verify_release.verify_release_catalog(
                compat_dir,
                allow_missing_rclone=True,
                allow_missing_mibee_nvr=True,
                allow_missing_songloft=True,
            )
            pub_key = compat_dir / "repository-public.pem"
            for pkg in compat_catalog["packages"]:
                pid = pkg["id"]
                self.assertNotIn("manifestFormat", pkg)
                asset = compat_dir / "bundles" / pkg["assetName"]
                with zipfile.ZipFile(asset) as envelope, zipfile.ZipFile(envelope.open("package.zip")) as bundle:
                    manifest = json.loads(bundle.read("manifest.json"))
                # Old Hub v1.6.1 parser accepts 11/11 compat bundles (no bridge/lanRouting/lifecycle/diagnostics/logging).
                self.assertTrue(is_legacy_v16_compatible_manifest(manifest), f"{pid} compat manifest broke v1.6.1")
                validate_legacy_v16_manifest_keys(manifest)
                # New Hub also accepts 11/11 compat bundles and resolves identical metadata via fallback.
                validate_manifest(manifest, for_install=True)
                spec = json.loads((REPO_ROOT / "adapters" / pid / "spec.json").read_text(encoding="utf-8"))
                decl_manifest = validate_manifest(_spec_to_manifest(spec), for_install=True)
                self.assertEqual(
                    resolve_manifest_bridge(manifest, app_id=pid),
                    resolve_manifest_bridge(decl_manifest, app_id=pid),
                )
                self.assertEqual(
                    resolve_manifest_lifecycle(manifest, plugin_id=pid),
                    resolve_manifest_lifecycle(decl_manifest, plugin_id=pid),
                )
                # Compat catalog branch helper accepts compat assets.
                entry, _ = prepare_catalog_branch.entry_from_asset(
                    asset, pkg["releaseTag"], pub_key, pkg["channel"], manifest_format=MANIFEST_FORMAT_COMPAT
                )
                self.assertNotIn("manifestFormat", entry)

            # 2. Declarative catalog is explicitly distinguishable before download/install (11/11 pass on new Hub).
            decl_catalog = decl_info["catalog"]
            self.assertEqual(decl_catalog.get("manifestFormat"), MANIFEST_FORMAT_DECLARATIVE)
            self.assertEqual(len(decl_catalog["packages"]), 11)
            verify_release.verify_release_catalog(
                decl_dir,
                allow_missing_rclone=True,
                allow_missing_mibee_nvr=True,
                allow_missing_songloft=True,
            )
            for pkg in decl_catalog["packages"]:
                pid = pkg["id"]
                self.assertEqual(pkg.get("manifestFormat"), MANIFEST_FORMAT_DECLARATIVE)
                asset = decl_dir / "bundles" / pkg["assetName"]
                with zipfile.ZipFile(asset) as envelope, zipfile.ZipFile(envelope.open("package.zip")) as bundle:
                    manifest = json.loads(bundle.read("manifest.json"))
                self.assertTrue(bool(DECLARATIVE_MANIFEST_KEYS & manifest.keys()))
                self.assertFalse(is_legacy_v16_compatible_manifest(manifest))
                with self.assertRaises(SignatureError):
                    validate_legacy_v16_manifest_keys(manifest)
                validate_manifest(manifest, for_install=True)
                # Fail-closed: compat catalog branch MUST reject declarative .mihub assets.
                with self.assertRaises(SignatureError):
                    prepare_catalog_branch.entry_from_asset(
                        asset, pkg["releaseTag"], pub_key, pkg["channel"], manifest_format=MANIFEST_FORMAT_COMPAT
                    )
                # Declarative catalog branch accepts declarative .mihub assets.
                entry, _ = prepare_catalog_branch.entry_from_asset(
                    asset, pkg["releaseTag"], pub_key, pkg["channel"], manifest_format=MANIFEST_FORMAT_DECLARATIVE
                )
                self.assertEqual(entry.get("manifestFormat"), MANIFEST_FORMAT_DECLARATIVE)

            # 3. Fail-closed: compat catalog.json cannot advertise a declarative-only package entry.
            mixed_dir = root / "catalog-mixed"
            mixed_dir.mkdir()
            mixed_doc = copy.deepcopy(compat_catalog)
            mixed_doc["packages"][0]["manifestFormat"] = MANIFEST_FORMAT_DECLARATIVE
            (mixed_dir / "catalog.json").write_text(json.dumps(mixed_doc), encoding="utf-8")
            sign_detached(mixed_dir / "catalog.json", key, mixed_dir / "catalog.json.sig")
            with self.assertRaises(SignatureError):
                load_verified_catalog(mixed_dir, pub_key)

            # 4. New Hub MarketSources prefers catalog-v2 (declarative) when available and falls back to catalog (compat).
            installer_root = root / "nas-root"
            installer = HubInstaller(compat_dir, pub_key, "u10001", installer_root, execute_system=False)
            compat_urls = {
                f"{GITHUB_RAW_CATALOG}/catalog.json": (compat_dir / "catalog.json").read_bytes(),
                f"{GITHUB_RAW_CATALOG}/catalog.json.sig": (compat_dir / "catalog.json.sig").read_bytes(),
            }
            both_urls = {
                **compat_urls,
                f"{GITHUB_RAW_CATALOG_V2}/catalog.json": (decl_dir / "catalog.json").read_bytes(),
                f"{GITHUB_RAW_CATALOG_V2}/catalog.json.sig": (decl_dir / "catalog.json.sig").read_bytes(),
            }

            def _make_reader(url_map: dict[str, bytes]):
                def _read(url: str, _limit: int, **_kwargs) -> bytes:
                    if url not in url_map:
                        raise OSError(f"404 {url}")
                    return url_map[url]
                return _read

            sources_fallback = MarketSources(installer, _make_reader(compat_urls), _make_reader({}))
            official = next(s for s in sources_fallback.list() if s.id == OFFICIAL)
            doc_compat, err_compat = sources_fallback.snapshot(official, force=True)
            self.assertIsNone(err_compat)
            self.assertNotIn("manifestFormat", doc_compat)

            sources_v2 = MarketSources(installer, _make_reader(both_urls), _make_reader({}))
            doc_v2, err_v2 = sources_v2.snapshot(official, force=True)
            self.assertIsNone(err_v2)
            self.assertEqual(doc_v2.get("manifestFormat"), MANIFEST_FORMAT_DECLARATIVE)

    def test_declarative_catalog_v2_requires_full_bootstrap_before_single_plugin_release(self) -> None:
        """Regression: compat catalog (11 plugins) + initial catalog-v2 single-plugin release.
        - Before refs/heads/catalog-v2 exists, single-plugin declarative release (e.g. webdav) must be rejected
          with guidance to run plugins-changed first so MarketSources.snapshot() never drops 10 plugins.
        - Initial plugins-changed selects all 11 plugins; once catalog-v2 is initialized with all 11 plugins,
          MarketSources.snapshot() returns all 11 packages and subsequent single-plugin releases work normally.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root / "signing.pem"
            compat_dir = root / "catalog-compat"
            decl_dir = root / "catalog-declarative"

            compat_info = build_catalog.build_catalog(
                compat_dir,
                key,
                create_key=True,
                allow_missing_rclone=True,
                allow_missing_mibee_nvr=True,
                allow_missing_songloft=True,
                manifest_format=MANIFEST_FORMAT_COMPAT,
            )
            pub_key = compat_dir / "repository-public.pem"
            self.assertEqual(len(compat_info["catalog"]["packages"]), 11)

            # 1. Before catalog-v2 exists (current_catalog=None), single-plugin declarative release is blocked.
            with self.assertRaisesRegex(ValueError, r"catalog-v2.*plugins-changed"):
                actions_release.select_plugin_ids(
                    "webdav", None, source=REPO_ROOT, manifest_format=MANIFEST_FORMAT_DECLARATIVE
                )
            with self.assertRaisesRegex(ValueError, r"catalog-v2.*plugins-changed"):
                actions_release.required_go_version(
                    "nvr", None, source=REPO_ROOT, manifest_format=MANIFEST_FORMAT_DECLARATIVE
                )

            # assemble() also fails fast before building/staging a partial catalog-v2.
            assemble_out = root / "assemble-webdav-v2"
            ns = argparse.Namespace(
                target="webdav",
                output=assemble_out,
                signing_key=key,
                rehearsal=True,
                companion_zip=None,
                rclone_bin=None,
                mibee_nvr_bin=None,
                attest_checksums=None,
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
            )
            with (
                patch.object(actions_release, "OFFICIAL", pub_key),
                patch.object(actions_release.publication, "branch_head", return_value=None),
                self.assertRaisesRegex(ValueError, r"catalog-v2.*plugins-changed"),
            ):
                actions_release.assemble(ns, "a" * 40, root / "assemble-work")

            # 2. Defense in depth: _publish_plugins() rejects a manually staged single-plugin initial catalog-v2.
            decl_info = build_catalog.build_catalog(
                decl_dir,
                key,
                create_key=False,
                release_tag=build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG,
                allow_missing_rclone=True,
                allow_missing_mibee_nvr=True,
                allow_missing_songloft=True,
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
            )
            decl_catalog = decl_info["catalog"]
            self.assertEqual(len(decl_catalog["packages"]), 11)
            webdav_pkg = next(p for p in decl_catalog["packages"] if p["id"] == "webdav")
            webdav_asset = decl_dir / "bundles" / webdav_pkg["assetName"]
            webdav_entry, _ = prepare_catalog_branch.entry_from_asset(
                webdav_asset,
                build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG,
                pub_key,
                webdav_pkg["channel"],
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
            )
            staged_partial = root / "staged-partial-v2"
            (staged_partial / "assets").mkdir(parents=True)
            (staged_partial / "assets" / webdav_asset.name).write_bytes(webdav_asset.read_bytes())
            prepare_catalog_branch.make_batch_candidate(
                current=None,
                items=[(webdav_entry, staged_partial / "assets" / webdav_asset.name)],
                tag={"webdav": build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG},
                public_key=pub_key,
                signing_key=key,
                output=staged_partial / "catalog",
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
            )
            partial_plan = {
                "tag": build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG,
                "catalogRef": actions_release.publication.DECLARATIVE_CATALOG_REF,
                "manifestFormat": MANIFEST_FORMAT_DECLARATIVE,
                "baseCatalog": "",
                "commit": "a" * 40,
                "plugins": [{
                    "id": "webdav",
                    "name": webdav_entry["name"],
                    "version": webdav_entry["version"],
                    "assetName": webdav_asset.name,
                    "channel": webdav_entry["channel"],
                    "releaseTag": build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG,
                    "policyOnly": False,
                }],
            }
            (staged_partial / "plan.json").write_text(json.dumps(partial_plan), encoding="utf-8")
            with (
                patch.object(actions_release, "OFFICIAL", pub_key),
                patch.object(actions_release.publication, "branch_head", return_value=None),
                self.assertRaisesRegex(ValueError, r"Initial refs/heads/catalog-v2.*plugins-changed"),
            ):
                actions_release._publish_plugins(
                    "a" * 40,
                    staged_partial,
                    root / "publish-work",
                    manifest_format=MANIFEST_FORMAT_DECLARATIVE,
                )

            # 3. Initial bootstrap with plugins-changed selects all 11 plugins and produces a complete catalog-v2.
            bootstrap_ids = actions_release.select_plugin_ids(
                actions_release.PLUGINS_TARGET,
                None,
                source=REPO_ROOT,
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
            )
            self.assertEqual(bootstrap_ids, list(build_catalog.ALL_PLUGIN_IDS))
            self.assertEqual(len(bootstrap_ids), 11)

            # Feed both 11-plugin compat catalog and 11-plugin catalog-v2 to MarketSources.snapshot().
            installer = HubInstaller(compat_dir, pub_key, "u10001", root / "nas-root", execute_system=False)

            def _snapshot_with(v2_dir: Path) -> tuple[dict | None, str | None]:
                url_map = {
                    f"{GITHUB_RAW_CATALOG}/catalog.json": (compat_dir / "catalog.json").read_bytes(),
                    f"{GITHUB_RAW_CATALOG}/catalog.json.sig": (compat_dir / "catalog.json.sig").read_bytes(),
                    f"{GITHUB_RAW_CATALOG_V2}/catalog.json": (v2_dir / "catalog.json").read_bytes(),
                    f"{GITHUB_RAW_CATALOG_V2}/catalog.json.sig": (v2_dir / "catalog.json.sig").read_bytes(),
                }

                def _read(url: str, _limit: int, **_kwargs) -> bytes:
                    if url not in url_map:
                        raise OSError(f"404 {url}")
                    return url_map[url]

                sources = MarketSources(installer, _read, lambda *_a, **_k: b"")
                official = next(s for s in sources.list() if s.id == OFFICIAL)
                return sources.snapshot(official, force=True)

            doc_v2, err_v2 = _snapshot_with(decl_dir)
            self.assertIsNone(err_v2)
            self.assertEqual(doc_v2.get("manifestFormat"), MANIFEST_FORMAT_DECLARATIVE)
            self.assertEqual(
                sorted(p["id"] for p in doc_v2["packages"]),
                sorted(build_catalog.ALL_PLUGIN_IDS),
            )

            # 4. Once catalog-v2 is initialized, single-plugin release (webdav) is allowed and preserves all 11 plugins.
            self.assertEqual(
                actions_release.select_plugin_ids(
                    "webdav", decl_catalog, source=REPO_ROOT, manifest_format=MANIFEST_FORMAT_DECLARATIVE
                ),
                ["webdav"],
            )
            decl_branch_base = root / "catalog-v2-branch-base"
            (decl_branch_base / "icons").mkdir(parents=True)
            for name in ("catalog.json", "catalog.json.sig"):
                (decl_branch_base / name).write_bytes((decl_dir / name).read_bytes())
            for icon in (decl_dir / "icons").iterdir():
                (decl_branch_base / "icons" / icon.name).write_bytes(icon.read_bytes())

            updated_webdav = {**webdav_entry, "autoUpdate": False}
            updated_v2_dir = root / "catalog-v2-after-webdav"
            prepare_catalog_branch.make_batch_candidate(
                current=decl_branch_base,
                items=[(updated_webdav, staged_partial / "assets" / webdav_asset.name)],
                tag={"webdav": build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG},
                public_key=pub_key,
                signing_key=key,
                output=updated_v2_dir,
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
            )
            prepare_catalog_branch.verify_batch_candidate(
                current=decl_branch_base,
                candidate=updated_v2_dir,
                assets=[staged_partial / "assets" / webdav_asset.name],
                tag={"webdav": build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG},
                public_key=pub_key,
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
            )
            doc_after, err_after = _snapshot_with(updated_v2_dir)
            self.assertIsNone(err_after)
            self.assertEqual(
                sorted(p["id"] for p in doc_after["packages"]),
                sorted(build_catalog.ALL_PLUGIN_IDS),
            )
            webdav_after = next(p for p in doc_after["packages"] if p["id"] == "webdav")
            self.assertIs(webdav_after.get("autoUpdate"), False)

    def test_dual_catalog_mirrors_consistency_bootstrap_incremental_and_cnb_exclusion(self) -> None:
        """Regression: synthetic compat + catalog-v2 mirror metadata consistency & CNB exclusion.
        - Initial catalog-v2 bootstrap inherits compat catalog's explicit empty githubMirrors ([]), not 3 defaults.
        - Incremental catalog-v2 plugin update refreshes drifted v2 githubMirrors to compat's [] while keeping all 11 plugins.
        - MarketSources.snapshot() and Source.icon_urls() preserve explicit empty githubMirrors and never advertise CNB for catalog-v2.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key = root / "signing.pem"
            compat_dir = root / "catalog-compat"
            decl_dir = root / "catalog-declarative"

            build_catalog.build_catalog(
                compat_dir,
                key,
                create_key=True,
                allow_missing_rclone=True,
                allow_missing_mibee_nvr=True,
                allow_missing_songloft=True,
                manifest_format=MANIFEST_FORMAT_COMPAT,
            )
            pub_key = compat_dir / "repository-public.pem"

            # Prepare clean compat index directory and explicitly clear its githubMirrors to [].
            compat_branch_base = root / "compat-branch-base"
            (compat_branch_base / "icons").mkdir(parents=True)
            for name in ("catalog.json", "catalog.json.sig"):
                (compat_branch_base / name).write_bytes((compat_dir / name).read_bytes())
            for icon in (compat_dir / "icons").iterdir():
                (compat_branch_base / "icons" / icon.name).write_bytes(icon.read_bytes())

            compat_cleared = root / "compat-branch-cleared"
            prepare_catalog_branch.make_mirrors_candidate(
                current=compat_branch_base,
                github_mirrors=[],
                public_key=pub_key,
                signing_key=key,
                output=compat_cleared,
                manifest_format=MANIFEST_FORMAT_COMPAT,
            )
            self.assertEqual(load_verified_catalog(compat_cleared, pub_key)["githubMirrors"], [])

            # Build all 11 declarative plugin assets.
            decl_info = build_catalog.build_catalog(
                decl_dir,
                key,
                create_key=False,
                release_tag=build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG,
                allow_missing_rclone=True,
                allow_missing_mibee_nvr=True,
                allow_missing_songloft=True,
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
            )
            decl_catalog = decl_info["catalog"]
            all_items = []
            for pkg in decl_catalog["packages"]:
                asset = decl_dir / "bundles" / pkg["assetName"]
                entry, _ = prepare_catalog_branch.entry_from_asset(
                    asset,
                    build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG,
                    pub_key,
                    pkg["channel"],
                    manifest_format=MANIFEST_FORMAT_DECLARATIVE,
                )
                all_items.append((entry, asset))

            # 1. _compat_catalog_github_mirrors reads explicit [] from compat catalog.
            with (
                patch.object(actions_release, "OFFICIAL", pub_key),
                patch.object(actions_release.publication, "branch_head", return_value="1" * 40),
                patch.object(actions_release.publication, "export_index", return_value=compat_cleared),
            ):
                synced = actions_release._compat_catalog_github_mirrors(root / "sync-work", public_key=pub_key)
            self.assertEqual(synced, [])

            # 2. Initial catalog-v2 bootstrap inherits explicit [] (not 3 default mirrors) and preserves all 11 plugins.
            bootstrapped_v2 = root / "bootstrapped-v2"
            prepare_catalog_branch.make_batch_candidate(
                current=None,
                items=all_items,
                tag=build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG,
                public_key=pub_key,
                signing_key=key,
                output=bootstrapped_v2,
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
                github_mirrors=synced,
            )
            prepare_catalog_branch.verify_batch_candidate(
                current=None,
                candidate=bootstrapped_v2,
                assets=[asset for _, asset in all_items],
                tag=build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG,
                public_key=pub_key,
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
                github_mirrors=synced,
            )
            bootstrapped_doc = load_verified_catalog(bootstrapped_v2, pub_key)
            self.assertEqual(bootstrapped_doc["githubMirrors"], [])
            self.assertEqual(bootstrapped_doc.get("manifestFormat"), MANIFEST_FORMAT_DECLARATIVE)
            self.assertEqual(
                sorted(p["id"] for p in bootstrapped_doc["packages"]),
                sorted(build_catalog.ALL_PLUGIN_IDS),
            )

            # 3. Incremental plugin update on a drifted catalog-v2 (carrying 3 default mirrors) refreshes githubMirrors to []
            #    while preserving all 11 plugins.
            drifted_v2 = root / "drifted-v2"
            (drifted_v2 / "icons").mkdir(parents=True)
            for name in ("catalog.json", "catalog.json.sig"):
                (drifted_v2 / name).write_bytes((decl_dir / name).read_bytes())
            for icon in (decl_dir / "icons").iterdir():
                (drifted_v2 / "icons" / icon.name).write_bytes(icon.read_bytes())
            self.assertEqual(len(load_verified_catalog(drifted_v2, pub_key)["githubMirrors"]), 3)

            webdav_entry, webdav_asset = next(item for item in all_items if item[0]["id"] == "webdav")
            updated_webdav = {**webdav_entry, "autoUpdate": False}
            refreshed_v2 = root / "refreshed-v2"
            prepare_catalog_branch.make_batch_candidate(
                current=drifted_v2,
                items=[(updated_webdav, webdav_asset)],
                tag={"webdav": build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG},
                public_key=pub_key,
                signing_key=key,
                output=refreshed_v2,
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
                github_mirrors=synced,
            )
            prepare_catalog_branch.verify_batch_candidate(
                current=drifted_v2,
                candidate=refreshed_v2,
                assets=[webdav_asset],
                tag={"webdav": build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG},
                public_key=pub_key,
                manifest_format=MANIFEST_FORMAT_DECLARATIVE,
                github_mirrors=synced,
            )
            refreshed_doc = load_verified_catalog(refreshed_v2, pub_key)
            self.assertEqual(refreshed_doc["githubMirrors"], [])
            self.assertEqual(
                sorted(p["id"] for p in refreshed_doc["packages"]),
                sorted(build_catalog.ALL_PLUGIN_IDS),
            )

            # 4. MarketSources.snapshot() & Source.icon_urls() preserve explicit [] and never advertise CNB for catalog-v2.
            installer = HubInstaller(compat_cleared, pub_key, "u10001", root / "nas-root", execute_system=False)
            requested_urls: list[str] = []
            url_map = {
                f"{GITHUB_RAW_CATALOG}/catalog.json": (compat_cleared / "catalog.json").read_bytes(),
                f"{GITHUB_RAW_CATALOG}/catalog.json.sig": (compat_cleared / "catalog.json.sig").read_bytes(),
                f"{GITHUB_RAW_CATALOG_V2}/catalog.json": (refreshed_v2 / "catalog.json").read_bytes(),
                f"{GITHUB_RAW_CATALOG_V2}/catalog.json.sig": (refreshed_v2 / "catalog.json.sig").read_bytes(),
            }

            def _read(url: str, _limit: int, **_kwargs) -> bytes:
                requested_urls.append(url)
                if url not in url_map:
                    raise OSError(f"404 {url}")
                return url_map[url]

            sources = MarketSources(installer, _read, lambda *_a, **_k: b"")
            official = next(s for s in sources.list() if s.id == OFFICIAL)
            doc, err = sources.snapshot(official, force=True)
            self.assertIsNone(err)
            self.assertEqual(doc.get("manifestFormat"), MANIFEST_FORMAT_DECLARATIVE)
            self.assertEqual(doc["githubMirrors"], [])
            self.assertEqual(sources.official_github_mirrors(doc), [])
            self.assertEqual(sorted(p["id"] for p in doc["packages"]), sorted(build_catalog.ALL_PLUGIN_IDS))
            self.assertFalse(any("cnb.cool" in u and "catalog-v2" in u for u in requested_urls))

            icon_candidates = official.icon_urls(
                "webdav.png", github_mirrors=[], catalog_branch="catalog-v2"
            )
            self.assertFalse(any("cnb.cool" in u and "catalog-v2" in u for _, u in icon_candidates))
            self.assertTrue(any("cnb.cool" in u and "/catalog/icons/webdav.png" in u for _, u in icon_candidates))


if __name__ == "__main__":
    unittest.main()
