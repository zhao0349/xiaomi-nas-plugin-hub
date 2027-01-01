"""Stdlib-only OpenSSL libcrypto / CLI crypto helpers for Xiaomi Cloud E2EE & KSS.

Uses opaque-pointer ctypes bindings to system OpenSSL libcrypto (AES-256-CTR /
AES-256-GCM / RC4) and the system `openssl` CLI for ephemeral RSA-2048 OAEP-SHA1
operations, avoiding any bundled .so wheels or third-party pip packages.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
from typing import Any

# Ensure CPython's ssl module maps bundled libcrypto on Windows/POSIX before lookup.
try:
    import _ssl  # noqa: F401
except ImportError:
    pass


class CryptoError(RuntimeError):
    """Raised when an OpenSSL cipher or RSA operation fails."""


_EVP_CTRL_GCM_SET_IVLEN = 0x9
_EVP_CTRL_GCM_GET_TAG = 0x10
_EVP_CTRL_GCM_SET_TAG = 0x11
_GCM_TAG_LEN = 16
# Opaque 4096-byte 8-byte-aligned buffer for OpenSSL RC4_KEY across ARM64/x86_64
# and OpenSSL 1.1/3.x (RC4_KEY is 258 * sizeof(RC4_INT), at most 2064 bytes).
_RC4_KEY_U64_COUNT = 512

_LIBCRYPTO: ctypes.CDLL | None = None
_LIBCRYPTO_ERR: str | None = None


def _bind_libcrypto(lib: ctypes.CDLL) -> ctypes.CDLL:
    c_void_p = ctypes.c_void_p
    c_int = ctypes.c_int
    c_int_p = ctypes.POINTER(c_int)
    c_size_t = ctypes.c_size_t

    lib.EVP_CIPHER_CTX_new.argtypes = []
    lib.EVP_CIPHER_CTX_new.restype = c_void_p
    lib.EVP_CIPHER_CTX_free.argtypes = [c_void_p]
    lib.EVP_CIPHER_CTX_free.restype = None
    lib.EVP_aes_256_ctr.argtypes = []
    lib.EVP_aes_256_ctr.restype = c_void_p
    lib.EVP_aes_256_gcm.argtypes = []
    lib.EVP_aes_256_gcm.restype = c_void_p
    lib.EVP_CipherInit_ex.argtypes = [c_void_p, c_void_p, c_void_p, c_void_p, c_void_p, c_int]
    lib.EVP_CipherInit_ex.restype = c_int
    lib.EVP_CipherUpdate.argtypes = [c_void_p, c_void_p, c_int_p, c_void_p, c_int]
    lib.EVP_CipherUpdate.restype = c_int
    lib.EVP_CipherFinal_ex.argtypes = [c_void_p, c_void_p, c_int_p]
    lib.EVP_CipherFinal_ex.restype = c_int
    lib.EVP_CIPHER_CTX_ctrl.argtypes = [c_void_p, c_int, c_int, c_void_p]
    lib.EVP_CIPHER_CTX_ctrl.restype = c_int

    rc4_set_key = getattr(lib, "RC4_set_key", None)
    rc4_fn = getattr(lib, "RC4", None)
    if rc4_set_key is not None and rc4_fn is not None:
        rc4_set_key.argtypes = [c_void_p, c_int, c_void_p]
        rc4_set_key.restype = None
        rc4_fn.argtypes = [c_void_p, c_size_t, c_void_p, c_void_p]
        rc4_fn.restype = None
    return lib


def _get_rc4_funcs() -> tuple[Any, Any] | None:
    """Return bound (RC4_set_key, RC4) functions if available in libcrypto."""
    try:
        lib = load_libcrypto()
    except CryptoError:
        return None
    rc4_set_key = getattr(lib, "RC4_set_key", None)
    rc4_fn = getattr(lib, "RC4", None)
    if rc4_set_key is None or rc4_fn is None:
        return None
    return rc4_set_key, rc4_fn


def load_libcrypto() -> ctypes.CDLL:
    """Load and cache the platform OpenSSL libcrypto shared library."""
    global _LIBCRYPTO, _LIBCRYPTO_ERR
    if _LIBCRYPTO is not None:
        return _LIBCRYPTO
    if _LIBCRYPTO_ERR is not None:
        raise CryptoError(_LIBCRYPTO_ERR)

    candidates: list[str] = []
    if sys.platform == "win32":
        dll_dir = pathlib.Path(sys.base_prefix) / "DLLs"
        if dll_dir.is_dir():
            candidates.extend(str(p) for p in sorted(dll_dir.glob("libcrypto*.dll"), reverse=True))
        found = ctypes.util.find_library("libcrypto-3") or ctypes.util.find_library("libcrypto")
        if found:
            candidates.append(found)
    else:
        candidates.extend(("libcrypto.so.3", "libcrypto.so.1.1", "libcrypto.dylib"))
        found = ctypes.util.find_library("crypto")
        if found:
            candidates.append(found)

    last_exc: Exception | None = None
    for cand in candidates:
        try:
            lib = ctypes.CDLL(cand)
            _LIBCRYPTO = _bind_libcrypto(lib)
            return _LIBCRYPTO
        except OSError as exc:
            last_exc = exc

    _LIBCRYPTO_ERR = f"无法加载系统 OpenSSL libcrypto：{last_exc or '未找到动态库'}"
    raise CryptoError(_LIBCRYPTO_ERR)


def find_openssl() -> str:
    """Locate the system openssl CLI binary."""
    found = shutil.which("openssl")
    if found:
        return found
    candidates = (
        pathlib.Path("/usr/bin/openssl"),
        pathlib.Path("/usr/local/bin/openssl"),
        pathlib.Path("/bin/openssl"),
        pathlib.Path("/usr/sbin/openssl"),
        pathlib.Path(r"C:\Program Files\Git\usr\bin\openssl.exe"),
        pathlib.Path(r"C:\Program Files\Git\ucrt64\bin\openssl.exe"),
        pathlib.Path(r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe"),
    )
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    raise CryptoError("未找到系统 openssl 可执行文件")


class Aes256CtrStream:
    """Streaming AES-256-CTR cipher backed by OpenSSL EVP."""

    def __init__(self, key: bytes, iv: bytes, *, encrypt: bool = False) -> None:
        if len(key) != 32:
            raise CryptoError(f"AES-256-CTR 密钥长度无效：{len(key)}")
        if len(iv) != 16:
            raise CryptoError(f"AES-256-CTR IV 长度无效：{len(iv)}")
        self._lib = load_libcrypto()
        ctx = self._lib.EVP_CIPHER_CTX_new()
        if not ctx:
            raise CryptoError("EVP_CIPHER_CTX_new 失败")
        self._ctx: int | None = ctx
        try:
            rc = self._lib.EVP_CipherInit_ex(
                ctx,
                self._lib.EVP_aes_256_ctr(),
                None,
                key,
                iv,
                1 if encrypt else 0,
            )
            if rc != 1:
                raise CryptoError("EVP_CipherInit_ex(AES-256-CTR) 失败")
        except Exception:
            self.close()
            raise

    def update(self, data: bytes) -> bytes:
        if self._ctx is None:
            raise CryptoError("AES-256-CTR 上下文已关闭")
        if not data:
            return b""
        out = ctypes.create_string_buffer(len(data) + 16)
        out_len = ctypes.c_int(0)
        rc = self._lib.EVP_CipherUpdate(self._ctx, out, ctypes.byref(out_len), data, len(data))
        if rc != 1:
            raise CryptoError("EVP_CipherUpdate(AES-256-CTR) 失败")
        return out.raw[: out_len.value]

    def finalize(self) -> bytes:
        if self._ctx is None:
            return b""
        out = ctypes.create_string_buffer(32)
        fin_len = ctypes.c_int(0)
        rc = self._lib.EVP_CipherFinal_ex(self._ctx, out, ctypes.byref(fin_len))
        self.close()
        if rc != 1:
            raise CryptoError("EVP_CipherFinal_ex(AES-256-CTR) 失败")
        return out.raw[: fin_len.value]

    def close(self) -> None:
        if self._ctx is not None:
            self._lib.EVP_CIPHER_CTX_free(self._ctx)
            self._ctx = None

    def __enter__(self) -> Aes256CtrStream:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def aes_256_gcm_encrypt(key: bytes, iv: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
    """Encrypt with AES-256-GCM and return ciphertext concatenated with the 16-byte tag."""
    if len(key) != 32:
        raise CryptoError(f"AES-256-GCM 密钥长度无效：{len(key)}")
    if not iv:
        raise CryptoError("AES-256-GCM IV 不能为空")
    lib = load_libcrypto()
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise CryptoError("EVP_CIPHER_CTX_new 失败")
    try:
        if lib.EVP_CipherInit_ex(ctx, lib.EVP_aes_256_gcm(), None, None, None, 1) != 1:
            raise CryptoError("EVP_CipherInit_ex(GCM init) 失败")
        if lib.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_SET_IVLEN, len(iv), None) != 1:
            raise CryptoError("设置 GCM IV 长度失败")
        if lib.EVP_CipherInit_ex(ctx, None, None, key, iv, 1) != 1:
            raise CryptoError("EVP_CipherInit_ex(GCM key/iv) 失败")
        n = ctypes.c_int(0)
        if aad and lib.EVP_CipherUpdate(ctx, None, ctypes.byref(n), aad, len(aad)) != 1:
            raise CryptoError("写入 GCM AAD 失败")
        out = ctypes.create_string_buffer(len(plaintext) + 16)
        out_len = 0
        if plaintext:
            if lib.EVP_CipherUpdate(ctx, out, ctypes.byref(n), plaintext, len(plaintext)) != 1:
                raise CryptoError("GCM 加密失败")
            out_len = n.value
        fin = ctypes.c_int(0)
        if lib.EVP_CipherFinal_ex(ctx, ctypes.byref(out, out_len), ctypes.byref(fin)) != 1:
            raise CryptoError("GCM 结束加密失败")
        tag = ctypes.create_string_buffer(_GCM_TAG_LEN)
        if lib.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_GET_TAG, _GCM_TAG_LEN, tag) != 1:
            raise CryptoError("读取 GCM 认证标签失败")
        return out.raw[: out_len + fin.value] + tag.raw
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def aes_256_gcm_decrypt(key: bytes, iv: bytes, ct_with_tag: bytes, aad: bytes = b"") -> bytes:
    """Decrypt AES-256-GCM ciphertext+tag16 and fail closed on authentication failure."""
    if len(key) != 32:
        raise CryptoError(f"AES-256-GCM 密钥长度无效：{len(key)}")
    if not iv:
        raise CryptoError("AES-256-GCM IV 不能为空")
    if len(ct_with_tag) < _GCM_TAG_LEN:
        raise CryptoError("AES-256-GCM 密文长度不足")
    ct_part = ct_with_tag[:-_GCM_TAG_LEN]
    tag_part = ct_with_tag[-_GCM_TAG_LEN:]
    lib = load_libcrypto()
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise CryptoError("EVP_CIPHER_CTX_new 失败")
    try:
        if lib.EVP_CipherInit_ex(ctx, lib.EVP_aes_256_gcm(), None, None, None, 0) != 1:
            raise CryptoError("EVP_CipherInit_ex(GCM init) 失败")
        if lib.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_SET_IVLEN, len(iv), None) != 1:
            raise CryptoError("设置 GCM IV 长度失败")
        if lib.EVP_CipherInit_ex(ctx, None, None, key, iv, 0) != 1:
            raise CryptoError("EVP_CipherInit_ex(GCM key/iv) 失败")
        n = ctypes.c_int(0)
        if aad and lib.EVP_CipherUpdate(ctx, None, ctypes.byref(n), aad, len(aad)) != 1:
            raise CryptoError("写入 GCM AAD 失败")
        out = ctypes.create_string_buffer(len(ct_part) + 16)
        out_len = 0
        if ct_part:
            if lib.EVP_CipherUpdate(ctx, out, ctypes.byref(n), ct_part, len(ct_part)) != 1:
                raise CryptoError("GCM 解密失败")
            out_len = n.value
        tag_buf = ctypes.create_string_buffer(tag_part, _GCM_TAG_LEN)
        if lib.EVP_CIPHER_CTX_ctrl(ctx, _EVP_CTRL_GCM_SET_TAG, _GCM_TAG_LEN, tag_buf) != 1:
            raise CryptoError("设置 GCM 认证标签失败")
        fin = ctypes.c_int(0)
        if lib.EVP_CipherFinal_ex(ctx, ctypes.byref(out, out_len), ctypes.byref(fin)) != 1:
            raise CryptoError("AES-256-GCM 认证标签校验失败")
        return out.raw[: out_len + fin.value]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def _der_read_tlv(buf: bytes, offset: int) -> tuple[int, int, int, int]:
    """Return (tag, content_start, content_end, next_offset) for a DER TLV element."""
    if offset + 2 > len(buf):
        raise CryptoError("ASN.1 DER 数据截断")
    tag = buf[offset]
    length = buf[offset + 1]
    pos = offset + 2
    if length & 0x80:
        num_bytes = length & 0x7F
        if num_bytes == 0 or pos + num_bytes > len(buf):
            raise CryptoError("ASN.1 DER 长度字段无效")
        length = int.from_bytes(buf[pos : pos + num_bytes], "big")
        pos += num_bytes
    end = pos + length
    if end > len(buf):
        raise CryptoError("ASN.1 DER 内容越界")
    return tag, pos, end, end


def spki_der_to_pkcs1_der(spki_der: bytes) -> bytes:
    """Extract the inner PKCS#1 RSAPublicKey DER from a SubjectPublicKeyInfo DER."""
    tag, s, e, _ = _der_read_tlv(spki_der, 0)
    if tag != 0x30:
        raise CryptoError("SPKI 顶层不是 SEQUENCE")
    # Skip AlgorithmIdentifier SEQUENCE
    alg_tag, _, _, pos = _der_read_tlv(spki_der, s)
    if alg_tag != 0x30:
        raise CryptoError("SPKI 缺少 AlgorithmIdentifier")
    # Read BIT STRING containing PKCS#1 RSAPublicKey
    bs_tag, bs_s, bs_e, _ = _der_read_tlv(spki_der, pos)
    if bs_tag != 0x03 or bs_s >= bs_e or spki_der[bs_s] != 0x00:
        raise CryptoError("SPKI 缺少有效 BIT STRING")
    pkcs1_der = spki_der[bs_s + 1 : bs_e]
    if not pkcs1_der or pkcs1_der[0] != 0x30:
        raise CryptoError("SPKI 内层不是 PKCS#1 SEQUENCE")
    return pkcs1_der


def spki_pem_to_pkcs1_pem(spki_pub_pem: bytes) -> str:
    """Convert an SPKI public key PEM to PKCS#1 RSA PUBLIC KEY PEM."""
    lines = [
        ln.strip()
        for ln in spki_pub_pem.decode("ascii").splitlines()
        if ln.strip() and not ln.strip().startswith("-----")
    ]
    spki_der = base64.b64decode("".join(lines))
    pkcs1_b64 = base64.b64encode(spki_der_to_pkcs1_der(spki_der)).decode("ascii")
    wrapped = [pkcs1_b64[i : i + 64] for i in range(0, len(pkcs1_b64), 64)]
    return "-----BEGIN RSA PUBLIC KEY-----\n" + "\n".join(wrapped) + "\n-----END RSA PUBLIC KEY-----\n"


def _write_temp_pem(directory: pathlib.Path, filename: str, data: bytes) -> pathlib.Path:
    target = directory / filename
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return target


def rsa_generate_2048_ephemeral() -> tuple[bytes, bytes, str]:
    """Generate an ephemeral RSA-2048 keypair via openssl CLI.

    Returns (priv_pem_bytes, spki_pub_pem_bytes, pkcs1_pub_pem_str).
    """
    ossl = find_openssl()
    with tempfile.TemporaryDirectory(prefix="xmhub-mcb-rsa-") as td:
        tdp = pathlib.Path(td)
        if os.name == "posix":
            os.chmod(tdp, 0o700)
        priv_path = tdp / "k.pem"
        pub_path = tdp / "p.pem"
        res_gen = subprocess.run(
            [ossl, "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(priv_path)],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if res_gen.returncode != 0 or not priv_path.is_file():
            raise CryptoError("生成临时 RSA-2048 密钥对失败")
        if os.name == "posix":
            os.chmod(priv_path, 0o600)
        res_pub = subprocess.run(
            [ossl, "pkey", "-in", str(priv_path), "-pubout", "-out", str(pub_path)],
            capture_output=True,
            timeout=15,
            check=False,
        )
        if res_pub.returncode != 0 or not pub_path.is_file():
            raise CryptoError("导出临时 RSA 公钥失败")
        priv_pem = priv_path.read_bytes()
        spki_pub_pem = pub_path.read_bytes()
    return priv_pem, spki_pub_pem, spki_pem_to_pkcs1_pem(spki_pub_pem)


def rsa_oaep_sha1_encrypt(spki_pub_pem: bytes, plaintext: bytes) -> bytes:
    """Encrypt bytes with RSA-OAEP(SHA-1, MGF1-SHA1) using openssl pkeyutl."""
    ossl = find_openssl()
    with tempfile.TemporaryDirectory(prefix="xmhub-mcb-enc-") as td:
        tdp = pathlib.Path(td)
        if os.name == "posix":
            os.chmod(tdp, 0o700)
        pub_path = _write_temp_pem(tdp, "pub.pem", spki_pub_pem)
        res = subprocess.run(
            [
                ossl,
                "pkeyutl",
                "-encrypt",
                "-pubin",
                "-inkey",
                str(pub_path),
                "-pkeyopt",
                "rsa_padding_mode:oaep",
                "-pkeyopt",
                "rsa_oaep_md:sha1",
                "-pkeyopt",
                "rsa_mgf1_md:sha1",
            ],
            input=plaintext,
            capture_output=True,
            timeout=15,
            check=False,
        )
    if res.returncode != 0 or not res.stdout:
        raise CryptoError("RSA-OAEP-SHA1 加密失败")
    return res.stdout


def rsa_oaep_sha1_decrypt(priv_pem: bytes, ciphertext: bytes) -> bytes:
    """Decrypt bytes with RSA-OAEP(SHA-1, MGF1-SHA1) using openssl pkeyutl."""
    ossl = find_openssl()
    with tempfile.TemporaryDirectory(prefix="xmhub-mcb-dec-") as td:
        tdp = pathlib.Path(td)
        if os.name == "posix":
            os.chmod(tdp, 0o700)
        priv_path = _write_temp_pem(tdp, "priv.pem", priv_pem)
        res = subprocess.run(
            [
                ossl,
                "pkeyutl",
                "-decrypt",
                "-inkey",
                str(priv_path),
                "-pkeyopt",
                "rsa_padding_mode:oaep",
                "-pkeyopt",
                "rsa_oaep_md:sha1",
                "-pkeyopt",
                "rsa_mgf1_md:sha1",
            ],
            input=ciphertext,
            capture_output=True,
            timeout=15,
            check=False,
        )
    if res.returncode != 0:
        raise CryptoError("RSA-OAEP-SHA1 解密失败")
    return res.stdout


class Rc4Stream:
    """Streaming RC4 cipher backed by OpenSSL libcrypto with pure-Python fallback.

    Supports arbitrary key lengths including 16B KSS keys. Uses low-level
    ``RC4_set_key`` / ``RC4`` symbols via ``ctypes.CDLL`` (which releases the GIL
    and avoids OpenSSL 3 legacy-provider requirements for ``EVP_rc4``), falling
    back to a pure-Python S-box loop when ``libcrypto`` or RC4 symbols are absent.
    """

    def __init__(self, key: bytes) -> None:
        key_bytes = key if isinstance(key, bytes) else bytes(key)
        if not key_bytes:
            raise CryptoError("RC4 密钥不能为空")
        self._rc4_fn: Any = None
        self._rc4_key: Any = None
        self._s: list[int] = []
        self._i = 0
        self._j = 0

        rc4_funcs = _get_rc4_funcs()
        if rc4_funcs is not None:
            rc4_set_key, rc4_fn = rc4_funcs
            rc4_key = (ctypes.c_uint64 * _RC4_KEY_U64_COUNT)()
            rc4_set_key(rc4_key, len(key_bytes), key_bytes)
            self._rc4_key = rc4_key
            self._rc4_fn = rc4_fn
            return

        s = list(range(256))
        j = 0
        key_len = len(key_bytes)
        for i in range(256):
            j = (j + s[i] + key_bytes[i % key_len]) & 0xFF
            s[i], s[j] = s[j], s[i]
        self._s = s

    def update(self, data: bytes) -> bytes:
        if not data:
            return b""
        if self._rc4_fn is not None:
            buf = data if isinstance(data, bytes) else bytes(data)
            out = ctypes.create_string_buffer(len(buf))
            self._rc4_fn(self._rc4_key, len(buf), buf, out)
            return out.raw
        s = self._s
        i = self._i
        j = self._j
        out_py = bytearray(len(data))
        for idx, b in enumerate(data):
            i = (i + 1) & 0xFF
            j = (j + s[i]) & 0xFF
            si = s[i]
            sj = s[j]
            s[i] = sj
            s[j] = si
            out_py[idx] = b ^ s[(si + sj) & 0xFF]
        self._i = i
        self._j = j
        return bytes(out_py)

    def finalize(self) -> bytes:
        return b""
