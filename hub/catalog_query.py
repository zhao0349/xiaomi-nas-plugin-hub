"""Catalog status projection, plugin metadata inspection, and install compatibility checks."""

from __future__ import annotations

from typing import Any

from .installer_primitives import HubError
from .manifest import CATEGORY_LABELS, PLUGIN_ID_RE, compare_semver, load_verified_catalog
from .native_paths import plugin_projection_key, plugin_socket_path, socket_bridge_enabled
from .registry import is_official_system_app
from .signing import SignatureError

VALID_CLEAN_MODES = ("none", "config", "all")

UNINSTALLED_OFFICIAL_STATUSES = frozenset(
    {"not_installed", "uninstalled", "uninstall", "uninstall_offline", "removed", "available"}
)
FALSY_REGISTRY_FLAGS = frozenset({"false", "0", "no", "off", "uninstalled", "not_installed"})


def _is_registry_flag_false(value: Any) -> bool:
    if value is False or value == 0:
        return True
    if isinstance(value, str):
        return value.strip().lower() in FALSY_REGISTRY_FLAGS
    return False


def _is_official_app_installed(record: dict[str, Any]) -> bool:
    if "install" in record and _is_registry_flag_false(record.get("install")):
        return False
    raw_status = str(record.get("status") or "").strip().lower()
    if raw_status in UNINSTALLED_OFFICIAL_STATUSES:
        return False
    return True


def evaluate_install_compatibility(
    installer: Any,
    manifest: dict[str, Any],
    fingerprint: str | None,
    *,
    channel: str = "manual",
    source_id: str | None = None,
    clean_mode: str = "none",
    hub_version: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    if not isinstance(clean_mode, str) or clean_mode not in VALID_CLEAN_MODES:
        raise HubError(f"Invalid cleanMode: {clean_mode!r}")
    installer._check_install_target_requirements(manifest, hub_version=hub_version)
    package_id = manifest["id"]
    previous_state = installer._load_installed_state_checked(manifest, fingerprint)
    previous_source = installer.installed_source(previous_state) if previous_state else None
    if source_id and previous_source and previous_source != source_id:
        raise HubError(
            "此插件已绑定其他来源。如需切换，请先卸载当前版本。",
            code="PLUGIN_SOURCE_MISMATCH",
            status_code=409,
        )

    installed_version = previous_state["manifest"]["version"] if previous_state else None
    if channel == "online" and installed_version is not None:
        if compare_semver(manifest["version"], installed_version) < 0:
            raise HubError(
                f"已安装版本 {installed_version} 高于待安装版本 {manifest['version']}，在线软件源不允许降级。",
                code="PLUGIN_DOWNGRADE",
                status_code=409,
            )

    required_clean_mode = installer._watermark_reset_clean_mode(package_id)
    clean_resets = clean_mode == "all" or (clean_mode == "config" and required_clean_mode == "config")

    if clean_resets:
        baseline = None
    else:
        retained = installer._read_retained_record(package_id)
        retained_path = installer.retained_dir / f"{package_id}.json"
        if (
            retained is None
            and (retained_path.exists() or retained_path.is_symlink())
            and installer._has_watermark_scoped_content(package_id)
        ):
            raise HubError(
                "插件留存数据的版本记录损坏，无法安全判断兼容性。请修复记录或先确认清理对应配置和数据。",
                code="PLUGIN_DATA_INCOMPATIBLE",
                status_code=409,
            )
        if previous_state is None and retained is not None and not installer._has_watermark_scoped_content(package_id):
            installer._prune_or_update_retained_after_clean(package_id)
            retained = None
        baseline = installer._combine_baseline(previous_state, retained)

    target_ver = manifest["version"]
    target_dv = manifest.get("dataVersion")
    target_explicit = type(target_dv) is int and target_dv >= 1
    target_eff_dv = target_dv if target_explicit else 1
    target_min_dv = manifest.get("minDataVersion", 1) if target_explicit else 1

    is_downgrade = False
    if baseline is None:
        status = "compatible"
        message = ""
    else:
        is_downgrade = compare_semver(target_ver, baseline["highestVersion"]) < 0
        stored_dv = baseline["dataVersion"]
        stored_explicit = bool(baseline["dataVersionExplicit"])
        from_ver = installed_version or baseline["highestVersion"]
        if not is_downgrade:
            stored_eff = stored_dv if stored_dv is not None else 1
            if stored_eff > target_eff_dv:
                status = "incompatible_data_newer"
                message = (
                    f"设备留存数据版本（v{stored_eff}）高于插件 {target_ver} 支持的最高版本（v{target_eff_dv}），"
                    "请先清理对应插件数据后再安装。"
                )
            elif stored_eff < target_min_dv:
                status = "incompatible_data_too_old"
                message = (
                    f"设备留存数据版本（v{stored_eff}）低于插件 {target_ver} 要求的最早兼容版本（v{target_min_dv}），"
                    "请先安装过渡版本升级数据，或清理对应插件数据后重装。"
                )
            else:
                status = "compatible"
                message = ""
        else:
            if not stored_explicit or not target_explicit:
                status = "incompatible_undeclared_downgrade"
                message = (
                    f"当前数据来源版本（{from_ver}）或待安装版本（{target_ver}）未声明数据格式版本，"
                    "无法确认降级兼容性。请先清理对应插件数据后再安装。"
                )
            elif (stored_dv or 1) > target_eff_dv:
                status = "incompatible_data_newer"
                message = (
                    f"设备留存数据版本（v{stored_dv}）高于插件 {target_ver} 支持的最高版本（v{target_eff_dv}），"
                    "请先清理对应插件数据后再安装。"
                )
            elif (stored_dv or 1) < target_min_dv:
                status = "incompatible_data_too_old"
                message = (
                    f"设备留存数据版本（v{stored_dv}）低于插件 {target_ver} 要求的最早兼容版本（v{target_min_dv}），"
                    "请先清理对应插件数据后重装。"
                )
            else:
                status = "compatible_downgrade"
                message = (
                    f"将从 {from_ver} 降级至 {target_ver}；数据格式版本兼容（v{target_eff_dv}），将保留当前配置与数据。"
                )

    incompatible = status.startswith("incompatible_")
    compat = {
        "status": status,
        "isDowngrade": is_downgrade,
        "installedVersion": installed_version,
        "highestRecordedVersion": baseline["highestVersion"] if baseline else None,
        "storedDataVersion": baseline["dataVersion"] if baseline else None,
        "storedDataVersionExplicit": bool(baseline["dataVersionExplicit"]) if baseline else False,
        "targetDataVersion": target_dv if target_explicit else None,
        "targetMinDataVersion": target_min_dv if target_explicit else None,
        "requiredCleanMode": required_clean_mode if incompatible else "none",
        "cleanTargetPaths": installer._resolve_clean_targets(package_id, required_clean_mode) if incompatible else [],
        "message": message,
    }
    return previous_state, compat


def plugin_info(
    installer: Any,
    package_id: str,
    *,
    market_prefix: str | None = None,
    verified_catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(package_id, str) or not PLUGIN_ID_RE.fullmatch(package_id):
        raise HubError(f"Invalid plugin id: {package_id!r}", code="INVALID_PLUGIN_ID", status_code=400)
    cat = installer.catalog_status(market_prefix=market_prefix, verified_catalog=verified_catalog)
    pkg = next((p for p in cat["packages"] if p["id"] == package_id), None)
    if pkg is None:
        raise HubError(f"未在目录中找到插件 {package_id}", code="PLUGIN_NOT_FOUND", status_code=404)

    states = installer._load_valid_managed_states()
    residual = pkg.get("residualData") or installer._inspect_residual_data(package_id)
    if pkg["managed"] and package_id in states:
        state, manifest = states[package_id]
        proj_key = plugin_projection_key(package_id, manifest)
        projected = bool(
            pkg.get("nativeProjectionAvailable") and state.get("nativeProjected") is True
        )
        service_unit = manifest["service"]
        storage = installer._build_managed_storage_breakdown(manifest)
        signature_status = pkg["signatureStatus"]
        stored_dv = pkg.get("storedDataVersion")
        stored_explicit = bool(pkg.get("storedDataVersionExplicit"))
        return {
            "id": package_id,
            "name": pkg["name"],
            "version": pkg["version"],
            "installedVersion": pkg["installedVersion"],
            "dataVersion": manifest.get("dataVersion"),
            "minDataVersion": manifest.get("minDataVersion"),
            "storedDataVersion": stored_dv,
            "storedDataVersionExplicit": stored_explicit,
            "residualData": residual,
            "retainedOnly": False,
            "category": pkg["category"],
            "categoryLabel": pkg["categoryLabel"],
            "summary": pkg.get("summary", ""),
            "extension": manifest.get("extension"),
            "icon": pkg.get("icon", ""),
            "status": pkg["status"],
            "statusLabel": pkg["statusLabel"],
            "managed": True,
            "channel": pkg.get("channel"),
            "installedAt": state.get("installedAt") if isinstance(state.get("installedAt"), int) else None,
            "installSource": pkg.get("sourceName") or {
                "official": "原作者签名（已验签）",
                "thirdParty": "第三方签名（已验签）",
                "unsigned": "手动安装（未签名）",
            }.get(signature_status, "签名来源暂不可核实"),
            "signatureStatus": signature_status,
            "signatureVerified": bool(pkg["signerFingerprint"]),
            "signerFingerprint": pkg["signerFingerprint"],
            "marketPackageAvailable": pkg["marketPackageAvailable"],
            "port": manifest["port"],
            "service": service_unit,
            "serviceStatus": installer._inspect_service_status(service_unit),
            "unixSocket": plugin_socket_path(package_id) if socket_bridge_enabled(manifest) else None,
            "nativeProjected": projected,
            "nativeProjectionAvailable": bool(pkg.get("nativeProjectionAvailable")),
            "nativeProjectionKey": proj_key if projected else None,
            "nativeProjectionUrl": (
                f"/plugin/{installer.uid_num}/{proj_key}/index.html#/"
                if projected and proj_key
                else None
            ),
            "installDir": manifest["paths"]["releaseRoot"],
            "dataDirs": storage["dataPaths"] or [installer._plugin_state_posix(package_id)],
            "externalUserDataNote": storage["externalUserDataNote"],
            "canClearCache": True,
            "storage": storage,
        }

    is_external = pkg["status"] == "external"
    storage = None if is_external else installer._build_uninstalled_storage_breakdown(package_id, residual=residual)
    sig_status = None if is_external else pkg.get("signatureStatus")
    signer_fp = None if is_external else pkg.get("signerFingerprint")
    if is_external:
        install_source = "外部渠道安装（只读）"
        ext_note = "该插件由外部渠道安装（非本中心托管），仅提供只读信息与安全入口，不统计占用或执行清理/升级。"
    elif pkg.get("retainedOnly"):
        src_label = pkg.get("sourceName") or ("内置第一方源" if pkg.get("sourceId") == "official" else "手动安装")
        install_source = "手动安装（未签名 · 已卸载保留数据）" if sig_status == "unsigned" else f"{src_label}（已卸载 · 保留数据）"
        ext_note = installer._EXTERNAL_USER_DATA_NOTE
    else:
        src_label = pkg.get("sourceName") or "社区签名仓库"
        install_source = f"{src_label}（未安装）"
        ext_note = (
            installer._EXTERNAL_USER_DATA_NOTE
            if storage is not None
            else "该插件尚未安装；下载与用户数据将与程序目录隔离存放。"
        )
    return {
        "id": package_id,
        "name": pkg["name"],
        "version": pkg["version"],
        "installedVersion": pkg["installedVersion"],
        "dataVersion": pkg.get("dataVersion"),
        "minDataVersion": pkg.get("minDataVersion"),
        "storedDataVersion": pkg.get("storedDataVersion"),
        "storedDataVersionExplicit": bool(pkg.get("storedDataVersionExplicit")),
        "residualData": residual,
        "retainedOnly": bool(pkg.get("retainedOnly")),
        "category": pkg["category"],
        "categoryLabel": pkg["categoryLabel"],
        "summary": pkg.get("summary", ""),
        "extension": pkg.get("extension"),
        "icon": pkg.get("icon", ""),
        "status": pkg["status"],
        "statusLabel": pkg["statusLabel"],
        "managed": False,
        "channel": pkg.get("channel"),
        "installedAt": None,
        "installSource": install_source,
        "signatureStatus": sig_status,
        "signatureVerified": False if is_external else bool(signer_fp),
        "signerFingerprint": signer_fp,
        "marketPackageAvailable": pkg["marketPackageAvailable"],
        "port": pkg.get("port"),
        "service": None,
        "serviceStatus": "external" if is_external else "not_installed",
        "unixSocket": None,
        "nativeProjected": False,
        "nativeProjectionAvailable": False,
        "nativeProjectionKey": None,
        "nativeProjectionUrl": None,
        "installDir": None,
        "dataDirs": storage["dataPaths"] if storage else [],
        "externalUserDataNote": ext_note,
        "canClearCache": False,
        "storage": storage,
    }


def catalog_status(
    installer: Any,
    *,
    market_prefix: str | None = None,
    verified_catalog: dict[str, Any] | None = None,
    ignore_rules: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return verified catalog enriched with unified categories, navigation, install status, and official app coexistence."""
    catalog = verified_catalog
    if catalog is None:
        if installer.catalog_dir == installer.hub_root / "catalog" and not (installer.catalog_dir / "catalog.json").exists():
            catalog = {"schemaVersion": 1, "packages": []}
        else:
            try:
                catalog = load_verified_catalog(installer.catalog_dir, installer.public_key)
            except SignatureError as exc:
                raise HubError(str(exc)) from exc

    inv = installer.inventory()
    reg = installer.registry.load()
    managed_states = installer._load_valid_managed_states()
    managed_units = [
        manifest["service"]
        for _, manifest in managed_states.values()
        if isinstance(manifest.get("service"), str) and manifest["service"].strip()
    ]
    service_statuses = installer._inspect_services_status(managed_units)
    suppressed_by_id: dict[str, dict[str, Any]] = {}
    packages: dict[str, dict[str, Any]] = {}
    for pkg in catalog["packages"]:
        if pkg.get("suppressUpdate") is True:
            suppressed_by_id[pkg["id"]] = pkg
            continue
        packages[pkg["id"]] = {**pkg, "marketPackageAvailable": True}
    for plugin_id, (state, manifest) in managed_states.items():
        signature_status, fingerprint = installer.installed_signer(state)
        bound = installer.installed_source(state)
        available = packages.get(plugin_id, {})
        if (
            not available
            or available.get("sourceId", "official") != bound
            or not fingerprint
            or fingerprint != (available.get("sourceFingerprint") or installer._key_fingerprint(installer.public_key))
        ):
            suppressed_entry = suppressed_by_id.get(plugin_id)
            suppressed_same_source = bool(
                suppressed_entry is not None
                and bound != "manual"
                and suppressed_entry.get("sourceId", "official") == bound
                and fingerprint
                and fingerprint == (suppressed_entry.get("sourceFingerprint") or installer._key_fingerprint(installer.public_key))
            )
            entry_payload: dict[str, Any] = {
                "id": plugin_id,
                "name": manifest["name"],
                "version": manifest["version"],
                "pluginId": manifest["pluginId"],
                "port": manifest["port"],
                "uiKey": manifest["paths"]["uiKey"],
                "category": manifest.get("category", "monitoring"),
                "summary": manifest.get("summary", ""),
                "extension": manifest.get("extension"),
                "icon": f"installed-icons/{plugin_id}.png",
                "marketPackageAvailable": False,
                "sourceId": bound,
                "sourceName": state.get("sourceName") or ("内置第一方源" if bound == "official" else "手动安装"),
                **({"dataVersion": manifest["dataVersion"]} if "dataVersion" in manifest else {}),
                **({"minDataVersion": manifest["minDataVersion"]} if "minDataVersion" in manifest else {}),
            }
            if not suppressed_same_source:
                entry_payload["sourceIssue"] = (
                    "此插件通过手动安装更新。" if bound == "manual" else "来源已停用、移除或下架了此插件。"
                )
            packages[plugin_id] = entry_payload
        packages[plugin_id]["signatureStatus"] = signature_status
        packages[plugin_id]["signerFingerprint"] = fingerprint
    retained_records = installer._load_retained_records()
    for retained_id, rec in retained_records.items():
        if retained_id in managed_states:
            continue
        residual_rec = installer._inspect_residual_data(retained_id, retained=rec, prune_if_empty=True)
        if not residual_rec["present"]:
            continue
        if retained_id not in packages and retained_id not in inv:
            meta = rec.get("metadata") if isinstance(rec.get("metadata"), dict) else {}
            retained_icon = installer.retained_dir / f"{retained_id}.png"
            has_icon = retained_icon.is_file() and not retained_icon.is_symlink()
            packages[retained_id] = {
                "id": retained_id,
                "name": str(meta.get("name") or retained_id),
                "version": str(meta.get("version") or rec.get("highestVersion") or "0.0.0"),
                "pluginId": meta.get("pluginId") or 0,
                "port": meta.get("port") or 0,
                "uiKey": str(meta.get("uiKey") or retained_id),
                "category": str(meta.get("category") or "monitoring"),
                "summary": str(meta.get("summary") or "已卸载 · 本地保留配置与数据"),
                "extension": meta.get("extension") if isinstance(meta.get("extension"), dict) else None,
                "icon": f"retained-icons/{retained_id}.png" if has_icon else "",
                "marketPackageAvailable": False,
                "retainedOnly": True,
                "sourceId": meta.get("sourceId"),
                "sourceName": meta.get("sourceName") or "手动安装",
                "signerFingerprint": meta.get("signerFingerprint"),
                "signatureStatus": meta.get("signatureStatus"),
                **({"dataVersion": meta["dataVersion"]} if type(meta.get("dataVersion")) is int else {}),
                **({"minDataVersion": meta["minDataVersion"]} if type(meta.get("minDataVersion")) is int else {}),
            }
    enriched: list[dict[str, Any]] = []

    for raw_pkg in packages.values():
        pkg = dict(raw_pkg)
        pkg_id = pkg["id"]
        state_entry = managed_states.get(pkg_id)
        cat = str(pkg.get("category", "monitoring"))
        pkg["category"] = cat if cat in CATEGORY_LABELS else "monitoring"
        pkg["categoryLabel"] = pkg.get("categoryLabel") or CATEGORY_LABELS[pkg["category"]]

        ui_key = str(pkg.get("uiKey") or pkg_id)
        pkg["uiKey"] = ui_key
        pkg["entryUrl"] = f"/plugin/{installer.uid_num}/{ui_key}/"
        bridge_manifest = state_entry[1] if state_entry else raw_pkg
        bridge_active = socket_bridge_enabled(bridge_manifest)
        if installer.community_only or market_prefix is not None or bridge_manifest.get("entry"):
            if bridge_active:
                prefix = market_prefix if market_prefix is not None else f"/plugin/{installer.uid_num}/pluginhub"
                pkg["entryUrl"] = f"{prefix}/apps/{pkg_id}/index.html#/"
            elif market_prefix is not None and state_entry and pkg["signatureStatus"] in ("thirdParty", "unsigned"):
                # The LAN listener only proxies the explicitly integrated Unix sockets.
                pkg["entryUrl"] = None

        item_inv = inv.get(pkg_id)
        if not item_inv:
            pkg["installedVersion"] = None
            pkg["managed"] = False
            pkg["status"] = "not_installed"
            pkg["retainedOnly"] = bool(pkg.get("retainedOnly"))
            pkg["statusLabel"] = "已卸载 · 保留数据" if pkg["retainedOnly"] else "未安装"
            source_id = pkg.get("sourceId") or ("official" if not pkg["retainedOnly"] else None)
            if not pkg.get("signerFingerprint"):
                if pkg.get("sourceFingerprint"):
                    pkg["signerFingerprint"] = pkg["sourceFingerprint"]
                elif source_id == "official" and not pkg["retainedOnly"]:
                    pkg["signerFingerprint"] = installer._key_fingerprint(installer.public_key)
            if not pkg.get("signatureStatus") and not pkg["retainedOnly"] and source_id:
                pkg["signatureStatus"] = (
                    "official" if source_id == "official" else ("thirdParty" if pkg.get("signerFingerprint") else None)
                )
        elif not item_inv.get("managed"):
            pkg["installedVersion"] = item_inv.get("version")
            pkg["managed"] = False
            pkg["entryUrl"] = installer._external_entry_url(
                ui_key, reg.get(pkg_id), market_prefix=market_prefix
            )
            pkg["status"] = "external"
            pkg["statusLabel"] = "外部安装"
        elif pkg_id not in reg and not installer.community_only:
            pkg["installedVersion"] = item_inv["version"]
            pkg["managed"] = True
            pkg["entryUrl"] = None
            pkg["status"] = "entry_missing"
            pkg["statusLabel"] = "客户端入口已移除"
        elif installer.community_only and state_entry is not None and installer._missing_managed_deployment(state_entry[1]):
            pkg["installedVersion"] = item_inv["version"]
            pkg["managed"] = True
            pkg["entryUrl"] = None
            pkg["status"] = "entry_missing"
            pkg["statusLabel"] = "部署文件缺失"
        else:
            installed_ver = str(item_inv.get("version") or "")
            pkg["installedVersion"] = installed_ver
            pkg["managed"] = True
            try:
                has_update = compare_semver(str(pkg["version"]), installed_ver) > 0
            except ValueError:
                has_update = False
            raw_rule = (ignore_rules or {}).get(f"plugin:{pkg_id}")
            active_rule: dict[str, Any] | None = None
            update_ignored = False
            if isinstance(raw_rule, dict):
                mode = raw_rule.get("mode")
                if mode == "all":
                    active_rule = {
                        "mode": "all",
                        "ignoredAt": raw_rule.get("ignoredAt"),
                    }
                    if has_update:
                        update_ignored = True
                elif mode == "version" and isinstance(raw_rule.get("version"), str):
                    ignored_ver = str(raw_rule["version"])
                    if has_update:
                        try:
                            if compare_semver(str(pkg["version"]), ignored_ver) <= 0:
                                active_rule = {
                                    "mode": "version",
                                    "version": ignored_ver,
                                    "ignoredAt": raw_rule.get("ignoredAt"),
                                }
                                update_ignored = True
                        except ValueError:
                            pass
                    else:
                        try:
                            if compare_semver(installed_ver, ignored_ver) < 0:
                                active_rule = {
                                    "mode": "version",
                                    "version": ignored_ver,
                                    "ignoredAt": raw_rule.get("ignoredAt"),
                                }
                        except ValueError:
                            pass
            if has_update and not update_ignored:
                pkg["status"] = "update_available"
                pkg["statusLabel"] = "可更新"
                pkg["updateIgnored"] = False
            else:
                pkg["status"] = "installed"
                pkg["statusLabel"] = "已安装"
                if has_update and update_ignored:
                    pkg["updateIgnored"] = True
                    pkg["rawUpdateAvailable"] = True
            if active_rule is not None:
                pkg["ignoreRule"] = active_rule

        residual = installer._inspect_residual_data(
            pkg_id,
            retained=retained_records.get(pkg_id),
            prune_if_empty=(not item_inv),
        )
        pkg["residualData"] = residual
        stored_dv = residual["storedDataVersion"]
        stored_exp = residual["dataVersionExplicit"]
        if stored_dv is None and state_entry is not None:
            inst_dv = state_entry[1].get("dataVersion")
            if type(inst_dv) is int and inst_dv >= 1:
                stored_dv = inst_dv
                stored_exp = True
        pkg["storedDataVersion"] = stored_dv
        pkg["storedDataVersionExplicit"] = stored_exp

        proj_key = plugin_projection_key(pkg_id, bridge_manifest)
        proj_available = bool(
            pkg["managed"]
            and state_entry is not None
            and socket_bridge_enabled(state_entry[1])
        )
        proj_enabled = bool(proj_available and state_entry is not None and state_entry[0].get("nativeProjected") is True)
        raw_inst_at = state_entry[0].get("installedAt") if state_entry else None
        pkg["installedAt"] = raw_inst_at if isinstance(raw_inst_at, int) and not isinstance(raw_inst_at, bool) else None
        pkg["nativeProjectionAvailable"] = proj_available
        pkg["nativeProjected"] = proj_enabled
        pkg["nativeProjectionKey"] = proj_key if proj_enabled else None
        if pkg["managed"] and state_entry is not None:
            raw_service = state_entry[1].get("service")
            service_unit = raw_service.strip() if isinstance(raw_service, str) else ""
            pkg["serviceStatus"] = service_statuses.get(service_unit, "unknown") if service_unit else "unknown"

        enriched.append(pkg)

    official_apps: list[dict[str, Any]] = []
    for key, record in sorted(reg.items()):
        if key in packages or key in ("communitystore", "pluginhub"):
            continue
        if not isinstance(record, dict) or not _is_official_app_installed(record):
            continue
        info = record.get("info") if isinstance(record.get("info"), dict) else {}
        frontend = record.get("frontend") if isinstance(record.get("frontend"), dict) else {}
        # RP05 reports enable=false for some running official apps.
        status_value = str(record.get("status") or "").strip().lower() or "unknown"
        raw_ver = info.get("version")
        ver_str = str(raw_ver).strip() if isinstance(raw_ver, str) and raw_ver.strip() else None
        official_apps.append(
            {
                "id": key,
                "name": str(info.get("name") or frontend.get("title") or key),
                "status": status_value,
                "healthy": status_value == "running",
                "installed": True,
                "version": ver_str,
                "pluginId": info.get("id"),
                "system": is_official_system_app(record, info),
            }
        )

    categories = catalog.get("categories") or [
        {"id": k, "label": v} for k, v in CATEGORY_LABELS.items()
    ]
    return {
        "schemaVersion": catalog["schemaVersion"],
        "name": catalog.get("name", "Xiaomi NAS Plugin Hub"),
        "generatedAt": catalog.get("generatedAt"),
        "categories": categories,
        "packages": enriched,
        "officialApps": official_apps,
    }
