"""Xiaomi Cloud Keybag / E2EE ("高级数据保护") protocol implementation.

Uses stdlib-only OpenSSL helpers from `crypto_openssl.py`.
No raw encryption keys, captcha codes, or encryptTokens are ever logged.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import struct
import zlib
from typing import Any

from crypto_openssl import (
    CryptoError,
    aes_256_gcm_decrypt,
    aes_256_gcm_encrypt,
    rsa_generate_2048_ephemeral,
    rsa_oaep_sha1_decrypt,
    rsa_oaep_sha1_encrypt,
)

HSID = 2
CLIENT_SECURE_LEVEL = 900000
APP_ID = "micloud"
TAG = "1"
SPKI_RSA2048_PREFIX_B64 = "MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A"
TEXT_E2EE_HEADER = bytes([1, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 126])

HSM_PUBLIC_KEY_MAP: dict[int, str] = {
    101: "MIIBCgKCAQEAt4ET+vSMB2D2DNJyL/WT1oAQJbk7O1z0xuK62ml5C+SIEFDBi8Sy1N740lfaE4mLjp+xT+faXLwcwgQeu36E+TjrVG9aQAS5WC2x7eIrEMRUv2VGkhPhinHhaLeT8iOm2s89Lg0PyKkdku9E5GCThFw3Q3BLQbL2qwPtNZ/IlL+xA1JtbEM/v8ZiTXloIlq0keGxgFvDRcA0ktUvcAEQ5rIcqaHu0/Uhh7HFbFc0S+4i+2XL3iFEGsDmq+guGTigvZ7agQIRM37rTtTNLwrQXLu9XufysdgE2MRyDczyWTS/XoBZjt9Rn7goy4qVLVIqs48VhXTfnBnv6Zw+5y1wgQIDAQAB",
    111: "MIIBCgKCAQEAthdketvuYoM5j/fWQF5SUpfYyWekEjOFTVehNoIO/FK/i9ATZYxeSjeXmT5jprbrgdmNZz6lAyhQA0eY6pc5nT+uIRhdMPLKxFiPJl10jKiOgfpsrIOMkn+j/z7HodsFPpHiBvI9r6DvJiz78Q3znxsdQd9apTOCiscyRzgjOsKPecitwGoSX+VHYhDTmzQ2ojDU8VD5iougtbnbrSDX4MlZIKrnFYDqle5PBVNKzCyo5r511EIoQZ+hRyj9A48HZGYxGJigf4pW3esY00LCxo5/0SwDsZyFpEgq9SMm79H960e5TAAGSuJAS7vLQhtLnY3AouG2XE5z6/7CVJ2Q1QIDAQAB",
    112: "MIIBCgKCAQEAuXqY+SmYDr8oZQ7RMMhlG9ZOCnugre7RdI20XyaOLPZH+VvdvrnYCcteTytT05ZTeJOyuHx5T3OES280t2tZI5Q2+T0Rx6JHDyx+cE4l8fl8+X0WAz43bs//mE90Q1lhlmlzqZ5+GgQxjzJzo8l2mDg49J2pkPqM0qCJ/CnFRWakpWKB2Mf2gDnNFFg90yTHVIsYtko1CGLRGsDCX+502rUKQdlZfkkFSwFvoSbg5ehzvU3qaWyyDoVY9mExstTWqEFsxlX+it2gT/KxlJk50zZdDpsVr/a/mglqhvEEILpdUS4x66LfKx91NTwvSv27nI0Ld13HgTKKNGDxG38gGQIDAQAB",
    1011: "MIIBCgKCAQEAxGySR4qlcSksf6SO80vDkzdyYH4D5nZ3fY6ba0SVGC0FjpjqboeFiXm7czNrdG9o5tNaRW5uXE9fUC//2NeiwEVR/skRdj9+a2hUKzayXxOnaPoP+HXb5q5gKvKI9DdBZf95dj6uAna8joci4lrCtETR/kOl65ATgcD+oaoqM8DpX/8g3TGMaHra91gSvW1G8mZNUSdHHlrw1VlTtec5FMuJbSJYb8f/+WayVI+2bdfCQbUvNAGAY4xZGvTfEDdnC6DQDsGoFP0OC5lzTY6sKWqZ6nxcTjlHf5yjhlDFpMUyYbUsaEUh3P13wcsCsQU9y5OzJcBYCkji2abX20u7/wIDAQAB",
    1012: "MIIBCgKCAQEAy3RxPVdIN0wFj4x5L88wN7yLlIjhlRZBdQka18V6r8Gimk0fjAHGJqv/gRpLAKn3K8UZh5pQBGMLBs+rm1UIY4vdDO3CMZNwT3kzHu4TkH9E4FikoJ1lbJHPQ0K5PCMYQSm8GxrznJdBMyPiumONeCLJfiWiCXAAamGjfZtVlXg6IXn5EIjFN1u2+Q4+isQPiIAfyBxjatCJUir1ONSwR5IQqakG/3SLTrqjk26yLTI7jP2puGNBYCEDH6cOzqUFZl4E6+qLUmWdrikhdWjePbPsHGU+GDQCeOXkJOt1q2F8hhdFeE1Vv3IGjoYmjMFLLh7onipdGy/15WJ/RLk+AwIDAQAB",
    301: "MIIBCgKCAQEAvoikoeMxoOyvukQKaBOM4tipspuP5YNzlBcVNm0ej7YLlSGDEAccOpDXs0qq8e2w5iN84QB45sqpeeGRexudq9m8+ZhhbYS8B4hrZxHzxuqM9I18w4IZkjS5x4+wDRxW9Gfx1/fGGbVgsJsWMzTyaqFNOWW3S88qFMC+XAWeVv+DHrWGylHn6k4FWb1oS4vrpTcNnaJxYqlXnLSZXwzFuMNLDbz5DeP3Mff2eNx49xg95PaOtlCAv/RtA5JnFPCdn+HPCWilRLOiaR16KWIbsKJ24peMNHbrCk4Ix+Crv1oKbWba0Y3TaPjo1+nX01ZIpTQ+40hptyTkuUNw7tqX2QIDAQAB",
    302: "MIIBCgKCAQEAoIwQbXXC8/h0oqHZvCM8fR3E6g+hqdMqoc0n0HLw2APJsItdnXwXwqY5OhheuYdYHoga4AjABmOUxNwsq/iZnWbR4gj0EfjOfIAporeNt4SUuSfA8buQwOWl1fTGLZrZskqViHkt9Mi2/ua6IoEO2NA/Dh0xWPSUHTMnn5BNmn+D41lh8r2395RqBA58YYgHnF5W4wDrvkur3LAGWBe/1IlSlougAhLIFTiKEZ0S8soB0eer0771YBR8frvASRMkqA2iK8YoV7yWVlnoRlFC9l86o80yS4TFKGowl0ZVSznCVrxaty0LkzM8C88iHFk/CPmHksqK1/EYq43WpZQIVwIDAQAB",
    303: "MIIBCgKCAQEAsZsDF8qQMgNuKdDy8Mmd7+RK/B7lD3npx90s4cOtS1vOIiMe98vVOpuAPpu9Wmpt7KLEi9qXLZ0Jf4lbZAqoQtTWx7jkS/MVEmLSGjIdZyUNoam57HE3SSRlGy/EGOGiMCDRJHXX2kdt0ChzdVTxCRYfACizxjGRYSTANzZys3vGXu8PI7qbu2uwZUG3AwxrLXr1AqEE2CzRsx1OeGc+w58ZVii7Y3AnuHAacLH01eptku98aMdaNjW4gq9YjCF7iQSe6gxyv7Cia6TM2cx0vYPBXtSsWGvIMq/1SyhvmeAb2qFjLQwi7o185uyIDp3HzxmHRI3nTgEuoJN7Dvy/QQIDAQAB",
    304: "MIIBCgKCAQEAxFumGDAJcHdkA3PY9FjNmBHn0eYsm3QseRuVkM7GJg8NPgTAKWsvG8prXLAsN+L57YNyjH7X2Tu0whczmmB1xntTag5JEsm3XSIr9NWAZp4Ii2ug149vEckNunUpwhDJSHIngX5kBEzX3kJnyvr0OAt4NmWQ5EbTNruB+9UOAvuVXvnh9zGpV0jvve04YBXnYlyYMWEXjA4/ueCZzAT2AwJJOyllrNU0qrbjLwi4oX6ef66cMJKqaaTVAVwk3z+Q4Ec227SdoXvkVxbuqHbupq0LorpLEbUsmjtyrjjC4Ey0O1j5eM1pynO68rsB1lKMR6Qq+ijuKmAL4AT4ByoGswIDAQAB",
    305: "MIIBCgKCAQEAtXuwMjv9hPSUlXmUr6sISHp9Ecx3PavwMEG6UVYFuwuVR8miikB1uKNXY+kNeu9fwE+vkHg9VwqqWx00RIjdOz2y32Fqk13U1x3rUNfxRaKaj2QbbGvqipQsQo+1AulxAb6iHgqJt6MEb5NAlylKrUgD9yDeHamcm5bKPpjJly7XBUZzH2mO6nZutCyzJI177U/vjMfboKbngI4KA3hZxTG+IpUR0OfZBNP0k+4EXpW/1j1rf4qpY2XLJlMwQUT+rrIFyaa5w189ZVwXsugt6hXLJ/39YRowBv1HLWX2NTfnixeApW1Uc0lGSLEnoe2/h2ufakyAHDLQq+z9tjbBdwIDAQAB",
    306: "MIIBCgKCAQEAmyMvedLyKJKy6n+MO3XJFlcpoFLnLymoJilqfTG5O2Fgb6m9Xy+pe1EfINnJr2zHf9/ztersmFFSSKEm+of5y5XJ4QuGZx1NUJfa5yaB9mqk210SAxnhJkvRWsqQUxfP2LF2jd88HShogx4IbPUGlWb1H9VjsVK0S2abN/9Hjk7DVXwzKwHtpDhhqoylPQFZJoQx6DopBwvzN7mmpJECQxKCNg+3qvdTJV8pAoDqBXFJocDCETWojHMJzTjmcagD57JkOA0X/k4l/vyxzvR24qV3FUsJgLIe8f6mGUcl4asPJg8fnLbFnymvAS6H9uvAXx3UIm7jdZKSjFrD/rGkbwIDAQAB",
    307: "MIIBCgKCAQEA6EOScLs+glFIn3T8jptWkUP+B6Ds3EU/1PX6F71gmis2YqvvPQ+HBbwkV1y190yeLvC1wm1E7u7FVqBvynOe4hHrS8zI8g8F4dmlCoifhVdWhWSSheN41gp7CS7/d58h997k8oUJmjnXFP0gBvPFcxmZbU4s311AG0PL1vfKOPoSgSvDFeb4Q4fI7UjcQyQe0WACCrNHk/VukSLI6BMTeIZwV6ZDWYCK/awBOliAJOIa2BA/97ylCvCdvAgOE6TVNyaeIXJfrMXtVU6Ttj9yEdP0xoMRQ1DxiMvvOehzHMr4uG2f53DXGzJgZxXpRfG099ETL4jA9/Avah3GH9cVhQIDAQAB",
    308: "MIIBCgKCAQEApipb1t+CpLU6AmrTzCfZF5+kGiAcguaDxuEpkv/gvuCjDCoMjk36E1/uWWHUDWn9vFI/Qrguspre0Qfe6qh8k7jGpNgorYAkHim0ausFblR+vowl8l4vpxeftjHQCHJk84OQQQNmyvzQ2S5wcejj0GcPRwBbx2TL416R606e/r4SCg7rD5c+rzRi5xMWRptltqMRFSDGEnm9eT/Qsd/J5eWqgCvUM/i9yVx1OfCLrGwjeSIC9RuWSYWzzKeg9avzH2DZogcHGmFMJX/lhDcwSIU/GmsNdrV5zzxJ2dQCLrwBlZgwEDfxHY5EvJLfQ5YOpAZF5/60Hc3xtPdBGTECCQIDAQAB",
    309: "MIIBCgKCAQEApMmheXmQJfxr+aQdcF0Op6QP4Pes+zllroeq93QnWRvwa8AtsK4gJ9lWalkQ4Zs7Y/FVlbVnmUzDnvWrn3uRPkYCbCfdGUE4KeRgOtNaiIoxQGobN1XI0gyp8MgY2E+zxaKwLfN40VXtLjsS5YIjtegoqqp7EOSrKjgqqFppMBVCRcoNc08Vx9tHC/iuGzbb5mkEOMMQPXqp15d/Nyu774nHcqw4kyoynp2bSRCrDsT9T+NLlnawxhcr+4fd6ac62rbTjAkuEEa2XOWjuHKijSpj0kjDpa313cR3Le4b4SgsO85CQtJMOf3goLFQ0JVXp1hXTXO7wxwCKqYXh8KCJwIDAQAB",
    310: "MIIBCgKCAQEAr4BWukbMphNCqzvKbcEWupUtqSq7zd/NkT5e/pBh1816UHKTExPU850b9s7/o/Sl6w0HxeTi0MpoEQkICKoz/MbruaN5ZluFusj0Y0CYNAlCcHcFgEX1hjJ6oNTtvtKl069E8KKlKsX7C1vBppNOVwWXJiBsjliNLLhOfkQpR0K8PB0TqwmW+Tuerqet+XWcmNynjLidWZDhsf9FkEU1eoyUk28hV6kMbjDhTVpSXeVgDuoL+zbWtc7Jn+jMr2NBD+hJpSoPtgyf4KhmVQ5rvQ1UhtljPZxyANodHbQE//4Y7zuaJf1uEPRU2cIX9qC1CXi/Ax9IN5YDsPOg187SPwIDAQAB",
}

KEYBAG_ERROR_MAP: dict[int, tuple[str, str]] = {
    14000000: ("E2EE_CODE_WRONG", "6 位验证码错误，请重新核对输入"),
    32002: ("E2EE_CODE_EXPIRED", "验证码已过期，请重新触发推送"),
    10000000: ("E2EE_RATE_LIMITED", "今日验证码验证错误次数已达上限，请明天再试"),
}


class E2eeError(RuntimeError):
    """Structured error raised by Keybag / E2EE operations."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def b64u_encode(data: bytes) -> str:
    """URL-safe base64 without '=' padding."""
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64u_decode(text: str) -> bytes:
    """Lenient base64 / base64url decoder with automatic padding."""
    cleaned = re.sub(r"\s+", "", text).replace("-", "+").replace("_", "/")
    rem = len(cleaned) % 4
    if rem:
        cleaned += "=" * (4 - rem)
    return base64.b64decode(cleaned)


def spki_der_b64_to_pem(pkcs1_b64: str) -> bytes:
    """Convert an HSM PKCS#1 base64 public key into SPKI PEM bytes for openssl CLI."""
    spki_b64 = SPKI_RSA2048_PREFIX_B64 + re.sub(r"\s+", "", pkcs1_b64)
    lines = [spki_b64[i : i + 64] for i in range(0, len(spki_b64), 64)]
    return ("-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines) + "\n-----END PUBLIC KEY-----\n").encode("ascii")


def get_hsm_public_key_pem(zone: int) -> bytes:
    b64_key = HSM_PUBLIC_KEY_MAP.get(int(zone))
    if not b64_key:
        raise E2eeError("E2EE_UNKNOWN_ZONE", f"暂不支持的端到端加密区域（zone={zone}）", 502)
    return spki_der_b64_to_pem(b64_key)


def compute_client_sign(parts: list[str]) -> str:
    return b64u_encode(hashlib.sha256("~".join(parts).encode("utf-8")).digest())


def _encrypt_payload_for_hsm(data: dict[str, Any], hsm_spki_pem: bytes) -> list[str]:
    gcm_iv = os.urandom(12)
    gcm_key = os.urandom(32)
    gcm_aad = os.urandom(16)
    plaintext = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    gcm_ct = aes_256_gcm_encrypt(gcm_key, gcm_iv, plaintext, gcm_aad)
    hsm_ct = rsa_oaep_sha1_encrypt(hsm_spki_pem, gcm_key)
    return [b64u_encode(hsm_ct), b64u_encode(gcm_iv), b64u_encode(gcm_ct), b64u_encode(gcm_aad)]


def build_captcha_ticket(
    user_id: str | int,
    captcha_code: str,
    hsm_spki_pem: bytes,
    zone: int,
    nonce: Any,
    server_sign_zone: Any,
    tpub_string: str,
) -> str:
    uid = int(user_id)
    client_sign = compute_client_sign(
        [str(HSID), str(uid), str(CLIENT_SECURE_LEVEL), TAG, tpub_string, captcha_code]
    )
    payload = {
        "hsid": HSID,
        "userId": uid,
        "captchaCode": captcha_code,
        "clientSign": client_sign,
        "nonce": nonce,
        "clientSecureLevel": CLIENT_SECURE_LEVEL,
        "serverSignZone": server_sign_zone,
        "tag": TAG,
        "tpubString": tpub_string,
        "clientSignField": [
            "hsid",
            "userId",
            "clientSecureLevel",
            "tag",
            "tpubString",
            "captchaCode",
        ],
    }
    return "~".join([str(zone), *_encrypt_payload_for_hsm(payload, hsm_spki_pem)])


def build_appkey_ticket(
    user_id: str | int,
    encrypt_token: str,
    hsm_spki_pem: bytes,
    zone: int,
    nonce: Any,
    server_sign_zone: Any,
    tpub_string: str,
) -> str:
    uid = int(user_id)
    client_sign = compute_client_sign(
        [str(HSID), str(uid), str(CLIENT_SECURE_LEVEL), str(nonce), str(server_sign_zone), tpub_string, encrypt_token]
    )
    payload = {
        "hsid": HSID,
        "userId": uid,
        "encryptToken": encrypt_token,
        "clientSign": client_sign,
        "clientSecureLevel": CLIENT_SECURE_LEVEL,
        "tpubString": tpub_string,
        "nonce": nonce,
        "tag": TAG,
        "serverSignZone": server_sign_zone,
        "clientSignField": [
            "hsid",
            "userId",
            "clientSecureLevel",
            "nonce",
            "serverSignZone",
            "tpubString",
            "encryptToken",
        ],
    }
    return "~".join([str(zone), *_encrypt_payload_for_hsm(payload, hsm_spki_pem)])


def parse_keybag_ticket(
    gcm_data_b64: str,
    enc_gcm_key_b64: str,
    gcm_iv_b64: str,
    gcm_aad_b64: str,
    priv_pem: bytes,
) -> dict[str, Any]:
    gcm_key = rsa_oaep_sha1_decrypt(priv_pem, b64u_decode(enc_gcm_key_b64))
    plaintext = aes_256_gcm_decrypt(
        gcm_key,
        b64u_decode(gcm_iv_b64),
        b64u_decode(gcm_data_b64),
        b64u_decode(gcm_aad_b64),
    )
    return json.loads(plaintext.decode("utf-8"))


def calc_block_iv(record_iv_16: bytes, block_index: int) -> bytes:
    """Compute the per-4MiB-block AES-256-CTR IV: (recordIV + ((4 * idx) << 16)) mod 2^128."""
    if len(record_iv_16) != 16:
        raise E2eeError("E2EE_INVALID_IV", f"recordIV 长度无效：{len(record_iv_16)}", 502)
    new_iv = bytearray(record_iv_16)
    flag = 4 * int(block_index)
    for i in range(len(new_iv) - 3, -1, -1):
        val = new_iv[i] + flag
        new_iv[i] = val % 256
        if val < 256:
            break
        flag = val // 256
    return bytes(new_iv)


def unwrap_record_key(encrypt_info: dict[str, Any], app_keys: dict[int, str]) -> tuple[bytes, bytes]:
    """Unwrap (record_key_32, record_iv_16) and strictly verify big-endian CRC32."""
    app_key_ver_raw = encrypt_info.get("appKeyVersion")
    enc_rk_b64 = str(encrypt_info.get("encryptedRecordKey") or "")
    rec_iv_b64 = str(encrypt_info.get("recordIV") or "")
    if app_key_ver_raw is None or not enc_rk_b64 or not rec_iv_b64:
        raise E2eeError("E2EE_METADATA_INVALID", "云端返回的端到端加密元数据不完整", 502)
    try:
        app_key_ver = int(app_key_ver_raw)
    except (TypeError, ValueError) as exc:
        raise E2eeError("E2EE_METADATA_INVALID", "appKeyVersion 格式无效", 502) from exc

    app_key_b64 = app_keys.get(app_key_ver)
    if not app_key_b64:
        raise E2eeError(
            "E2EE_UNLOCK_REQUIRED",
            f"缺少版本 {app_key_ver} 的端到端解密密钥，请先通过 6 位验证码解锁高级数据保护",
            409,
        )

    try:
        raw = b64u_decode(enc_rk_b64)
    except (binascii.Error, ValueError) as exc:
        raise E2eeError("E2EE_METADATA_INVALID", "云端返回的 encryptedRecordKey 编码无效", 502) from exc
    if len(raw) <= 20:
        raise E2eeError("E2EE_RECORD_KEY_CORRUPT", "encryptedRecordKey 长度异常", 502)
    ct_with_tag = raw[:-4]
    expected_crc = struct.unpack(">I", raw[-4:])[0]
    try:
        record_iv = b64u_decode(rec_iv_b64)
    except (binascii.Error, ValueError) as exc:
        raise E2eeError("E2EE_METADATA_INVALID", "云端返回的 recordIV 编码无效", 502) from exc
    if len(record_iv) != 16:
        raise E2eeError("E2EE_INVALID_IV", f"recordIV 长度异常：{len(record_iv)}", 502)
    try:
        app_key_bytes = b64u_decode(app_key_b64)
    except (binascii.Error, ValueError) as exc:
        raise E2eeError("E2EE_METADATA_INVALID", "本地保存的 appKey 编码无效", 502) from exc
    try:
        record_key = aes_256_gcm_decrypt(app_key_bytes, record_iv, ct_with_tag, b"")
    except CryptoError as exc:
        raise E2eeError("E2EE_DECRYPT_FAILED", "recordKey AES-GCM 解包失败", 502) from exc
    actual_crc = zlib.crc32(record_key) & 0xFFFFFFFF
    if actual_crc != expected_crc:
        raise E2eeError("E2EE_CRC_MISMATCH", "recordKey 大端序 CRC32 校验失败", 502)
    return record_key, record_iv


def decrypt_e2ee_text_with_key(
    ciphertext_b64: str,
    record_key: bytes,
    record_iv: bytes,
    *,
    allow_plaintext_fallback: bool = True,
) -> str:
    """Decrypt a Xiaomi Cloud E2EE text field using an unwrapped `(record_key, record_iv)`."""
    if not ciphertext_b64:
        return ""
    text = str(ciphertext_b64)
    try:
        raw = b64u_decode(text)
    except Exception as exc:
        if allow_plaintext_fallback:
            return text
        raise E2eeError("E2EE_DECRYPT_FAILED", "文本密文 Base64 解码失败", 502) from exc

    if raw.startswith(TEXT_E2EE_HEADER):
        ct = raw[len(TEXT_E2EE_HEADER) :]
        try:
            plain = aes_256_gcm_decrypt(record_key, record_iv, ct, b"")
        except CryptoError as exc:
            raise E2eeError("E2EE_DECRYPT_FAILED", "文本端到端解密失败", 502) from exc
        return plain.decode("utf-8", errors="replace")

    if len(raw) > 16:
        try:
            plain = aes_256_gcm_decrypt(record_key, record_iv, raw, b"")
            return plain.decode("utf-8", errors="replace")
        except CryptoError as exc:
            if not allow_plaintext_fallback:
                raise E2eeError("E2EE_DECRYPT_FAILED", "文本端到端解密失败", 502) from exc
            return text

    if allow_plaintext_fallback:
        return text
    raise E2eeError("E2EE_DECRYPT_FAILED", "文本密文格式无效", 502)


def decrypt_e2ee_text(
    ciphertext_b64: str,
    encrypt_info: dict[str, Any] | None,
    app_keys: dict[int, str],
    *,
    allow_plaintext_fallback: bool = True,
) -> str:
    """Decrypt a Xiaomi Cloud E2EE text field using `encryptInfo` and `micloud` appKeys."""
    if not ciphertext_b64:
        return ""
    if not isinstance(encrypt_info, dict) or not encrypt_info.get("encryptedRecordKey"):
        return str(ciphertext_b64)
    record_key, record_iv = unwrap_record_key(encrypt_info, app_keys)
    return decrypt_e2ee_text_with_key(
        ciphertext_b64,
        record_key,
        record_iv,
        allow_plaintext_fallback=allow_plaintext_fallback,
    )


def keybag_unwrap_response(payload: dict[str, Any]) -> dict[str, Any]:
    if "code" in payload:
        code = payload.get("code")
        if code != 0:
            code_int = int(code) if isinstance(code, (int, str)) and str(code).lstrip("-").isdigit() else -1
            if code_int in KEYBAG_ERROR_MAP:
                err_code, msg = KEYBAG_ERROR_MAP[code_int]
                raise E2eeError(err_code, msg, 400 if code_int in (14000000, 32002) else 429)
            raise E2eeError("E2EE_KEYBAG_ERROR", f"小米云密钥服务返回错误（code={code}）", 502)
        data = payload.get("data")
        return data if isinstance(data, dict) else {}
    return payload


class E2eeClient:
    """High-level Keybag client wrapping a MiCloud HTTP session object."""

    def __init__(self, cloud_client: Any) -> None:
        self._client = cloud_client

    def get_enc_info(self) -> dict[str, Any]:
        st, payload = self._client.get_json(f"/mic/keybag/v1/getEncInfo?hsid={HSID}&appId={APP_ID}")
        if st != 200:
            raise E2eeError("E2EE_HTTP_ERROR", f"获取加密状态失败（HTTP {st}）", 502)
        return keybag_unwrap_response(payload)

    def push_captcha(self) -> None:
        data_json = json.dumps({"hsid": HSID, "from": "pc"}, separators=(",", ":"))
        st, payload = self._client.post_form_json("/mic/keybag/v1/keybagCaptchaPush", {"data": data_json})
        if st != 200:
            raise E2eeError("E2EE_PUSH_FAILED", f"推送 6 位验证码失败（HTTP {st}）", 502)
        keybag_unwrap_response(payload)

    def _fetch_appkeys_by_token(
        self,
        user_id: str,
        encrypt_token: str,
        namespace: str,
        last_appkey_version: int = 0,
    ) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        cur_last = int(last_appkey_version)
        for _page in range(50):
            enc_info = self.get_enc_info()
            zone = int(enc_info["zone"])
            nonce = enc_info["nonce"]
            server_sign_zone = enc_info["serverSignZone"]
            hsm_pem = get_hsm_public_key_pem(zone)
            priv_pem, _, tpub_string = rsa_generate_2048_ephemeral()
            client_token_ticket = build_appkey_ticket(
                user_id, encrypt_token, hsm_pem, zone, nonce, server_sign_zone, tpub_string
            )
            req_data = {
                "hsid": HSID,
                "shaType": "SHA1",
                "nameSpace": namespace,
                "clientTokenTicket": client_token_ticket,
                "appId": APP_ID,
                "nonce": nonce,
                "tpubString": tpub_string,
                "clientSecureLevel": CLIENT_SECURE_LEVEL,
                "lastAppKeyVersion": cur_last,
            }
            st, raw = self._client.post_form_json(
                "/mic/keybag/v1/getAppkeyByToken",
                {"data": json.dumps(req_data, separators=(",", ":"))},
            )
            if st != 200:
                raise E2eeError("E2EE_KEY_FETCH_FAILED", f"拉取 {namespace} 密钥失败（HTTP {st}）", 502)
            res = keybag_unwrap_response(raw)
            dec = parse_keybag_ticket(
                res["appkeyTicket"],
                res["tephemeralKey"],
                res["ephemeralKeyIv"],
                res["ephemeralKeyAad"],
                priv_pem,
            )
            page = dec.get("appKey") or []
            collected.extend(page)
            if not page:
                break
            cur_last = min(int(item["appKeyVersion"]) for item in page)
            if len(page) < 5 or cur_last <= 1:
                break
        return collected

    def unlock_with_captcha(self, user_id: str, captcha_code: str) -> dict[str, Any]:
        clean_code = str(captcha_code or "").strip()
        if not re.fullmatch(r"\d{6}", clean_code):
            raise E2eeError("E2EE_INVALID_CODE", "请输入 6 位纯数字验证码", 400)
        enc_info = self.get_enc_info()
        if enc_info.get("e2eeStatus") != "open":
            return {
                "e2eeStatus": str(enc_info.get("e2eeStatus") or "close"),
                "zone": enc_info.get("zone"),
                "maxAppKeyVersion": None,
                "gallery": [],
                "micloud": [],
            }
        zone = int(enc_info["zone"])
        nonce = enc_info["nonce"]
        server_sign_zone = enc_info["serverSignZone"]
        max_ver = (enc_info.get("maxAppkey") or {}).get("appKeyVersion")
        hsm_pem = get_hsm_public_key_pem(zone)
        priv_pem, _, tpub_string = rsa_generate_2048_ephemeral()
        client_ticket = build_captcha_ticket(
            user_id, clean_code, hsm_pem, zone, nonce, server_sign_zone, tpub_string
        )
        req_data = {
            "hsid": HSID,
            "shaType": "SHA1",
            "nameSpace": "gallery",
            "clientTicket": client_ticket,
            "appId": APP_ID,
            "nonce": nonce,
            "tpubString": tpub_string,
            "clientSecureLevel": CLIENT_SECURE_LEVEL,
        }
        st, raw = self._client.post_form_json(
            "/mic/keybag/v1/getAppkeyTokenByCaptcha",
            {"data": json.dumps(req_data, separators=(",", ":"))},
        )
        if st != 200:
            raise E2eeError("E2EE_UNLOCK_FAILED", f"校验 6 位验证码失败（HTTP {st}）", 502)
        res = keybag_unwrap_response(raw)
        dec = parse_keybag_ticket(
            res["tokenAppkeyTicket"],
            res["tephemeralKey"],
            res["ephemeralKeyIv"],
            res["ephemeralKeyAad"],
            priv_pem,
        )
        encrypt_token = str(dec["encryptToken"])
        gallery_keys = list(dec.get("appKey") or [])
        total_cnt = int(res.get("totalAppKeyCnt") or len(gallery_keys))
        if len(gallery_keys) < total_cnt and gallery_keys:
            last_ver = min(int(item["appKeyVersion"]) for item in gallery_keys)
            more = self._fetch_appkeys_by_token(user_id, encrypt_token, "gallery", last_appkey_version=last_ver)
            by_ver = {int(k["appKeyVersion"]): k for k in gallery_keys}
            for item in more:
                by_ver[int(item["appKeyVersion"])] = item
            gallery_keys = [by_ver[v] for v in sorted(by_ver, reverse=True)]

        micloud_keys = self._fetch_appkeys_by_token(user_id, encrypt_token, "micloud", last_appkey_version=0)
        return {
            "e2eeStatus": "open",
            "zone": zone,
            "maxAppKeyVersion": max_ver,
            "gallery": gallery_keys,
            "micloud": micloud_keys,
        }
