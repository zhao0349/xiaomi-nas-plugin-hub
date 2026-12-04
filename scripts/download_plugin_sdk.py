#!/usr/bin/env python3
"""从指定 Hub Release 下载插件 SDK，验证发行签名、版本与 SHA-256。"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from urllib.error import HTTPError
from urllib.request import urlopen


RELEASES = "https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download"
PUBLIC_KEY_TAG = "v1.1.0"
PUBLIC_KEY_SHA256 = "b75e02cedf6244df4b18a9fe4f40fbb5f3c36f19c8b6150b687f47f8f9eb232a"


def download_sdk(version: str, output: Path) -> dict:
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("请输入完整的 Hub 稳定版本号，例如 1.3.2。")
    if shutil.which("openssl") is None:
        raise ValueError("找不到 openssl，请先将 OpenSSL 加入 PATH。")

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        directory = Path(temp)
        archive = directory / f"xmhub-plugin-{version}.pyz"
        metadata = archive.with_suffix(".json")
        signature = metadata.with_suffix(".json.sig")
        key = directory / "repository-public.pem"
        for asset in (metadata, signature, key, archive):
            tag = PUBLIC_KEY_TAG if asset == key else f"v{version}"
            url = f"{RELEASES}/{tag}/{asset.name}"
            try:
                with urlopen(url, timeout=30) as response, asset.open("wb") as target:
                    shutil.copyfileobj(response, target)
            except HTTPError as exc:
                if exc.code == 404:
                    raise ValueError(f"{tag} 尚未提供 {asset.name}，请核对发行页中的版本和附件。") from exc
                raise

        der = subprocess.check_output(["openssl", "pkey", "-pubin", "-in", key, "-outform", "DER"])
        if hashlib.sha256(der).hexdigest() != PUBLIC_KEY_SHA256:
            raise ValueError("下载的公钥与项目发行指纹不符。")
        subprocess.run(["openssl", "dgst", "-sha256", "-verify", key, "-signature", signature, metadata],
                       check=True, stdout=subprocess.DEVNULL)
        record = json.loads(metadata.read_bytes())
        if not isinstance(record, dict) or not all(
            isinstance(record.get(field), str) and record[field].strip()
            for field in ("sourceCommit", "minHubVersion")
        ):
            raise ValueError("SDK 签名清单缺少来源提交或最低 Hub 版本。")
        with archive.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        if (record["file"], record["version"], record["sha256"]) != (archive.name, version, digest):
            raise ValueError("SDK 文件名、版本或摘要与签名清单不符。")
        archive.replace(output)
        return record


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", help="发行标签去掉 v 后的版本号")
    parser.add_argument("--output", type=Path, help="保存路径，默认使用带版本号的 .pyz 文件名")
    args = parser.parse_args()
    dest = args.output or Path(f"xmhub-plugin-{args.version}.pyz")
    try:
        record = download_sdk(args.version, dest)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"获取 SDK 失败：{exc}\n")
    print(f"已验签并保存到 {dest}。来源提交 {record['sourceCommit']}，最低 Hub {record['minHubVersion']}。")


if __name__ == "__main__":
    main()
