"""Tests for declarative catalog-v2 bootstrap, dual-catalog mirror sync, and CNB exclusion."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hub.installer import HubInstaller
from hub.manifest import (
    MANIFEST_FORMAT_COMPAT,
    MANIFEST_FORMAT_DECLARATIVE,
    load_verified_catalog,
)
from hub.market_sources import OFFICIAL, MarketSources
from hub.mirror_transport import GITHUB_RAW_CATALOG, GITHUB_RAW_CATALOG_V2
from scripts import actions_release, build_catalog, prepare_catalog_branch
from tests._helpers import (
    REPO_ROOT,
    full_catalog_fixture,
    full_declarative_catalog_fixture,
)


class DeclarativeCatalogV2Test(unittest.TestCase):
    def test_declarative_catalog_v2_requires_full_bootstrap_before_single_plugin_release(self) -> None:
        """Regression: compat catalog (11 plugins) + initial catalog-v2 single-plugin release.
        - Before refs/heads/catalog-v2 exists, single-plugin declarative release (e.g. webdav) must be rejected
          with guidance to run plugins-changed first so MarketSources.snapshot() never drops 10 plugins.
        - Initial plugins-changed selects all 11 plugins; once catalog-v2 is initialized with all 11 plugins,
          MarketSources.snapshot() returns all 11 packages and subsequent single-plugin releases work normally.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            compat_dir, pub_key, key = full_catalog_fixture()
            compat_catalog = json.loads((compat_dir / "catalog.json").read_text(encoding="utf-8"))
            self.assertEqual(len(compat_catalog["packages"]), 11)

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
            decl_dir, _, _ = full_declarative_catalog_fixture(
                release_tag=build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG
            )
            decl_catalog = json.loads((decl_dir / "catalog.json").read_text(encoding="utf-8"))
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
            compat_dir, pub_key, key = full_catalog_fixture()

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

            # Reuse all 11 cached declarative plugin assets.
            decl_dir, _, _ = full_declarative_catalog_fixture(
                release_tag=build_catalog.DECLARATIVE_PLUGINS_RELEASE_TAG
            )
            decl_catalog = json.loads((decl_dir / "catalog.json").read_text(encoding="utf-8"))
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
