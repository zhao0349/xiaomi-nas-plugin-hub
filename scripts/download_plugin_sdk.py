#!/usr/bin/env python3
"""从指定 SDK Release（或旧版 Hub 随附 Release）下载插件 SDK，验证发行签名与版本。"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
import zipfile


RELEASES = "https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download"
PUBLIC_KEY_TAG = "v1.1.0"
PUBLIC_KEY_SHA256 = "b75e02cedf6244df4b18a9fe4f40fbb5f3c36f19c8b6150b687f47f8f9eb232a"
SDK_VERSION_MEMBER = "plugin_sdk/VERSION"
MIN_HUB_MEMBER = "plugin_sdk/MIN_HUB_VERSION"

# This script also runs outside a checkout, before hub.signing is available.
if os.name == "nt":
    OPENSSL_CANDIDATES = (
        r"C:\Program Files\Git\usr\bin\openssl.exe",
        r"C:\Program Files\Git\ucrt64\bin\openssl.exe",
        r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe",
    )
elif sys.platform == "darwin":
    # Prefer Homebrew OpenSSL over the system's LibreSSL when PATH is incomplete.
    OPENSSL_CANDIDATES = (
        "/opt/homebrew/bin/openssl",
        "/opt/homebrew/opt/openssl@3/bin/openssl",
        "/usr/local/opt/openssl@3/bin/openssl",
        "/usr/local/bin/openssl",
        "/usr/bin/openssl",
    )
else:
    OPENSSL_CANDIDATES = ("/usr/bin/openssl", "/usr/local/bin/openssl", "/bin/openssl", "/usr/sbin/openssl")


def _fallback_identity(path: Path) -> tuple[int, int] | None:
    try:
        # The path was already resolved. Reject any new link at the target.
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK):
        return None
    if os.name == "posix" and (
        info.st_uid not in (0, os.getuid()) or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        return None
    return info.st_dev, info.st_ino


class _OpenSSL(NamedTuple):
    path: str
    fallback_identity: tuple[int, int] | None = None

    def checked_path(self) -> str:
        # Network downloads separate discovery, public key parsing and verification.
        if self.fallback_identity is not None and _fallback_identity(Path(self.path)) != self.fallback_identity:
            raise ValueError("备用 OpenSSL 文件或权限已变化，已停止验证。请检查安装位置和权限后重试。")
        return self.path


def _find_openssl() -> _OpenSSL:
    found = shutil.which("openssl", path=os.environ.get("PATH", ""))
    if found:
        return _OpenSSL(found)
    for candidate in OPENSSL_CANDIDATES:
        try:
            # Check and use the same target even for alternatives and Homebrew links.
            path = Path(candidate).resolve(strict=True)
        except (OSError, RuntimeError):  # Missing, inaccessible or cyclic link.
            continue
        identity = _fallback_identity(path)
        if identity is not None:
            return _OpenSSL(str(path), identity)
    raise ValueError("找不到 openssl，请检查安装位置和权限，或将可信的 OpenSSL 所在目录加入 PATH。")


def _is_not_found(exc: BaseException) -> bool:
    if isinstance(exc, HTTPError):
        return exc.code == 404
    return isinstance(exc, URLError) and isinstance(exc.reason, FileNotFoundError)


def _fetch(tag: str, name: str, dest: Path) -> None:
    url = f"{RELEASES}/{tag}/{name}"
    try:
        with urlopen(url, timeout=30) as response, dest.open("wb") as target:
            shutil.copyfileobj(response, target)
    except (HTTPError, URLError) as exc:
        if _is_not_found(exc):
            raise FileNotFoundError(f"{tag} 尚未提供 {name}，请核对发行页中的版本和附件。") from exc
        raise


def _verify_detached(openssl: _OpenSSL, key: Path, signature: Path, payload: Path) -> None:
    subprocess.run(
        [openssl.checked_path(), "dgst", "-sha256", "-verify", key, "-signature", signature, payload],
        check=True,
        stdout=subprocess.DEVNULL,
    )


def _sha256_file(path: Path) -> str:
    # The standalone downloader also runs on Python 3.10, before hashlib.file_digest.
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _read_sdk_info(archive: Path, expected_version: str) -> str:
    try:
        with zipfile.ZipFile(archive, "r") as zf:
            version = zf.read(SDK_VERSION_MEMBER).decode("ascii").strip()
            min_hub = zf.read(MIN_HUB_MEMBER).decode("ascii").strip()
    except (KeyError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
        raise ValueError("SDK 压缩包缺少有效的版本或最低 Hub 版本声明。") from exc
    if version != expected_version:
        raise ValueError(f"SDK 内置版本（{version}）与请求版本（{expected_version}）不符。")
    if not min_hub:
        raise ValueError("SDK 内置最低 Hub 版本为空。")
    return min_hub


def download_sdk(version: str, output: Path) -> dict:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("请输入完整的 SDK 稳定版本号，例如 1.6.0。")
    openssl = _find_openssl()

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        directory = Path(temp)
        archive = directory / f"xmhub-plugin-{version}.pyz"
        archive_sig = directory / f"{archive.name}.sig"
        key = directory / "repository-public.pem"
        try:
            _fetch(PUBLIC_KEY_TAG, key.name, key)
        except FileNotFoundError as exc:
            raise ValueError(str(exc)) from exc

        der = subprocess.check_output([openssl.checked_path(), "pkey", "-pubin", "-in", key, "-outform", "DER"])
        if hashlib.sha256(der).hexdigest() != PUBLIC_KEY_SHA256:
            raise ValueError("下载的公钥与项目发行指纹不符。")

        sdk_tag = f"sdk-v{version}"
        try:
            _fetch(sdk_tag, archive_sig.name, archive_sig)
        except FileNotFoundError:
            return _download_legacy_sdk(version, directory, key, output, openssl=openssl,
                                        sdk_tag=sdk_tag, sdk_sig_name=archive_sig.name)

        try:
            _fetch(sdk_tag, archive.name, archive)
        except FileNotFoundError as exc:
            raise ValueError(str(exc)) from exc

        _verify_detached(openssl, key, archive_sig, archive)
        min_hub = _read_sdk_info(archive, version)
        record = {
            "file": archive.name,
            "version": version,
            "releaseTag": sdk_tag,
            "minHubVersion": min_hub,
            "sha256": _sha256_file(archive),
        }
        archive.replace(output)
        return record


def _download_legacy_sdk(
    version: str,
    directory: Path,
    key: Path,
    output: Path,
    *,
    openssl: _OpenSSL,
    sdk_tag: str,
    sdk_sig_name: str,
) -> dict:
    archive = directory / f"xmhub-plugin-{version}.pyz"
    metadata = archive.with_suffix(".json")
    signature = metadata.with_suffix(".json.sig")
    tag = f"v{version}"
    for asset in (metadata, signature, archive):
        try:
            _fetch(tag, asset.name, asset)
        except FileNotFoundError as exc:
            if asset == metadata:
                raise ValueError(
                    f"未找到 SDK {version}：发行页既不存在 {sdk_tag}/{sdk_sig_name}，"
                    f"也不存在旧版 {tag}/{metadata.name}，请核对版本号与附件。"
                ) from exc
            raise ValueError(str(exc)) from exc
    _verify_detached(openssl, key, signature, metadata)
    record = json.loads(metadata.read_bytes())
    if not isinstance(record, dict) or not all(
        isinstance(record.get(field), str) and record[field].strip()
        for field in ("sourceCommit", "minHubVersion")
    ):
        raise ValueError("SDK 签名清单缺少来源提交或最低 Hub 版本。")
    digest = _sha256_file(archive)
    if (record.get("file"), record.get("version"), record.get("sha256")) != (archive.name, version, digest):
        raise ValueError("SDK 文件名、版本或摘要与签名清单不符。")
    archive.replace(output)
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="SDK 版本号（例如 1.6.0）")
    parser.add_argument("--output", type=Path, help="保存路径，默认使用带版本号的 .pyz 文件名")
    args = parser.parse_args()
    dest = args.output or Path(f"xmhub-plugin-{args.version}.pyz")
    try:
        record = download_sdk(args.version, dest)
    except subprocess.CalledProcessError as exc:
        step = "读取公钥" if exc.cmd[1] == "pkey" else "验证签名"
        hint = "请核对发行附件和 OpenSSL 版本。"
        if sys.platform == "darwin":
            hint += "若系统命令不兼容，请将可信的 Homebrew openssl@3/bin 目录放到 PATH 最前面。"
        parser.exit(1, f"获取 SDK 失败：OpenSSL {step}失败，未替换目标文件。{hint}\n")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"获取 SDK 失败：{exc}\n")
    source_commit = record.get("sourceCommit")
    if source_commit:
        print(f"已验签并保存到 {dest}。来源提交 {source_commit}，最低 Hub {record['minHubVersion']}。")
    else:
        print(f"已验签并保存到 {dest}。标签 {record['releaseTag']}，最低 Hub {record['minHubVersion']}。")


if __name__ == "__main__":
    main()
