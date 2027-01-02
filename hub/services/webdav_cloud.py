"""Import a single native rclone account and retain only supported options."""

import configparser
import io
import json
from datetime import datetime
from http import HTTPStatus

from shared.plugin_runtime.security import SecurityBoundaryError


DAV_PROVIDERS = {"webdav", "openlist"}
CLOUD_SITES = {
    "drive": "https://drive.google.com",
    "onedrive": "https://onedrive.live.com",
    "huaweidrive": "https://cloud.huawei.com",
    "pikpak": "https://mypikpak.com",
}
OAUTH_OPTIONS = {
    "drive": {"scope", "team_drive"},
    "onedrive": {"drive_id", "drive_type", "region", "access_scopes"},
    "huaweidrive": set(),
}
_SHARED = {"type", "token", "client_id", "client_secret", "root_folder_id"}


def invalid_account(message: str) -> SecurityBoundaryError:
    return SecurityBoundaryError("INVALID_CLOUD_ACCOUNT", message, int(HTTPStatus.BAD_REQUEST))


def parse_account(provider: str, text: str) -> dict[str, str]:
    source = text.strip()
    if len(source) > 65536:
        raise invalid_account("单个网盘的授权配置不能超过 64 KiB")
    if not source.startswith("["):
        source = "[remote]\n" + source
    parser = configparser.ConfigParser(interpolation=None, delimiters=("=",))
    try:
        parser.read_string(source)
        if len(parser.sections()) != 1 or parser.defaults():
            raise ValueError
        fields = dict(parser[parser.sections()[0]])
        if fields.get("type") != provider:
            raise ValueError
        if any(key not in _SHARED | OAUTH_OPTIONS[provider] for key in fields):
            raise invalid_account("配置中含有此网盘未支持的选项，请仅粘贴账号授权及网盘选择字段")
        if any(any(ord(c) < 32 or ord(c) == 127 for c in value) for value in fields.values()):
            raise ValueError
        token = json.loads(fields["token"])
        if not isinstance(token, dict) or not all(isinstance(token.get(key), str) and token[key]
                                                  for key in ("access_token", "refresh_token")):
            raise ValueError
        if provider == "onedrive" and (
            not fields.get("drive_id") or fields.get("drive_type") not in {"personal", "business", "documentLibrary"}
        ):
            raise invalid_account("OneDrive 配置缺少有效的 drive_id 或 drive_type，请在电脑授权时完成网盘选择")
    except (configparser.Error, ValueError, KeyError):
        raise invalid_account("请粘贴与所选网盘匹配的单个 rclone 配置，包含 type 和可刷新的 token") from None
    return fields


def account_config(fields: dict[str, str]) -> str:
    parser = configparser.ConfigParser(interpolation=None)
    parser["remote"] = fields
    result = io.StringIO()
    parser.write(result)
    return result.getvalue()


def refreshed_account(text: str) -> dict[str, str]:
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(text)
        if parser.sections() != ["remote"] or parser.defaults():
            raise ValueError
        fields = {key: parser["remote"][key] for key in ("token", "device_id", "captcha_token")
                  if parser["remote"].get(key)}
        if any(any(ord(c) < 32 or ord(c) == 127 for c in value) for value in fields.values()):
            raise ValueError
        if "token" in fields:
            token = json.loads(fields["token"])
            if not isinstance(token, dict) or not all(isinstance(token.get(key), str) and token[key]
                                                       for key in ("access_token", "refresh_token")):
                raise ValueError
        return fields
    except (configparser.Error, ValueError, KeyError):
        raise invalid_account("网盘授权更新格式无效，已保留原授权，请重新授权后重试") from None


def token_expiry(raw: str) -> float:
    try:
        expiry = json.loads(raw)["expiry"]
        return datetime.fromisoformat(expiry.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, KeyError, OSError, OverflowError, AttributeError):
        return 0
