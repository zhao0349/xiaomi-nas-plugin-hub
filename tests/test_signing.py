"""Unit tests for hub.signing SPKI decoding parity and cached test signing fixtures."""

from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import hub.signing as signing_mod
from hub.signing import (
    SignatureError,
    ensure_signing_key,
    find_openssl,
    public_key_der_sha256,
)
from tests._helpers import (
    REPO_ROOT,
    build_sample_catalog,
    default_test_signing_key,
    full_catalog_fixture,
)


def _openssl_der_sha256(public_key: Path) -> str:
    res = subprocess.run(
        [find_openssl(), "pkey", "-pubin", "-in", str(public_key), "-outform", "DER"],
        capture_output=True,
        check=True,
    )
    return hashlib.sha256(res.stdout).hexdigest()


def _wrap_public_key_pem(der_bytes: bytes) -> bytes:
    b64 = base64.b64encode(der_bytes).decode("ascii")
    lines = [b64[i : i + 64] for i in range(0, len(b64), 64)]
    return ("-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines) + "\n-----END PUBLIC KEY-----\n").encode("ascii")


class PublicKeyDerSha256Test(unittest.TestCase):
    def setUp(self) -> None:
        signing_mod._public_key_der_sha256_from_pem.cache_clear()

    def test_p256_matches_openssl_without_spawning_subprocess(self) -> None:
        release_pub = REPO_ROOT / ".github" / "release-signing.pub"
        expected_release = _openssl_der_sha256(release_pub)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            priv = work / "priv.pem"
            pub = work / "pub.pem"
            ensure_signing_key(priv, pub, create=True)
            expected_generated = _openssl_der_sha256(pub)

            signing_mod._public_key_der_sha256_from_pem.cache_clear()
            with patch.object(
                signing_mod.subprocess,
                "run",
                side_effect=AssertionError("expected pure-Python P-256 SPKI decode"),
            ):
                self.assertEqual(public_key_der_sha256(release_pub), expected_release)
                self.assertEqual(public_key_der_sha256(pub), expected_generated)
                # Repeat call hits lru_cache.
                self.assertEqual(public_key_der_sha256(pub), expected_generated)

            info = signing_mod._public_key_der_sha256_from_pem.cache_info()
            self.assertEqual(info.hits, 1)
            self.assertEqual(info.misses, 2)

    def test_fallback_matches_openssl_for_compressed_p256_and_p384_keys(self) -> None:
        openssl = find_openssl()
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            p256_priv = work / "p256.pem"
            p256_compressed_pub = work / "p256-compressed.pem"
            subprocess.run(
                [openssl, "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(p256_priv)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [
                    openssl, "ec", "-in", str(p256_priv), "-pubout",
                    "-conv_form", "compressed", "-out", str(p256_compressed_pub),
                ],
                check=True,
                capture_output=True,
            )

            p384_priv = work / "p384.pem"
            p384_pub = work / "p384-pub.pem"
            subprocess.run(
                [openssl, "ecparam", "-name", "secp384r1", "-genkey", "-noout", "-out", str(p384_priv)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [openssl, "ec", "-in", str(p384_priv), "-pubout", "-out", str(p384_pub)],
                check=True,
                capture_output=True,
            )

            self.assertEqual(public_key_der_sha256(p256_compressed_pub), _openssl_der_sha256(p256_compressed_pub))
            self.assertEqual(public_key_der_sha256(p384_pub), _openssl_der_sha256(p384_pub))

    def test_rejects_invalid_and_off_curve_pems_without_caching_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            # Off-curve point with valid 27-byte RFC 5480 P-256 SPKI prefix: (x=1, y=1) is not on P-256.
            off_curve_der = signing_mod._P256_SPKI_PREFIX + (1).to_bytes(32, "big") + (1).to_bytes(32, "big")
            off_curve_pub = work / "off-curve.pem"
            off_curve_pub.write_bytes(_wrap_public_key_pem(off_curve_der))

            # Out-of-range coordinate: x = p.
            out_of_range_der = (
                signing_mod._P256_SPKI_PREFIX
                + signing_mod._P256_P.to_bytes(32, "big")
                + (0).to_bytes(32, "big")
            )
            out_of_range_pub = work / "out-of-range.pem"
            out_of_range_pub.write_bytes(_wrap_public_key_pem(out_of_range_der))

            garbage_pub = work / "garbage.pem"
            garbage_pub.write_text("not a pem key\n", encoding="utf-8")

            for bad_key in (off_curve_pub, out_of_range_pub, garbage_pub):
                with self.subTest(bad_key=bad_key.name):
                    with self.assertRaisesRegex(SignatureError, f"Invalid public key PEM \\({bad_key.name}\\)"):
                        public_key_der_sha256(bad_key)

            # Exceptions must not be cached by lru_cache.
            self.assertEqual(signing_mod._public_key_der_sha256_from_pem.cache_info().currsize, 0)
            with self.assertRaises(SignatureError):
                public_key_der_sha256(garbage_pub)

    def test_rejects_symlinks(self) -> None:
        release_pub = REPO_ROOT / ".github" / "release-signing.pub"
        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "link.pem"
            try:
                link.symlink_to(release_pub)
            except OSError:
                self.skipTest("symlinks unavailable in this environment")
            with self.assertRaisesRegex(SignatureError, "not a regular file"):
                public_key_der_sha256(link)


class CachedTestSigningKeyFixtureTest(unittest.TestCase):
    def test_default_test_signing_key_is_distinct_from_full_catalog_and_reused_safely(self) -> None:
        _, catalog_pub, _ = full_catalog_fixture()
        cached_priv, cached_pub, cached_fp = default_test_signing_key()
        self.assertNotEqual(cached_fp, public_key_der_sha256(catalog_pub))
        self.assertEqual(cached_fp, public_key_der_sha256(cached_pub))

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            _, pub1, fp1 = build_sample_catalog(work / "v1")
            self.assertEqual(fp1, cached_fp)
            copied_key = work / "v1" / "keys" / "test-signing.pem"
            self.assertEqual(copied_key.read_bytes(), cached_priv.read_bytes())
            if os.name == "posix":
                self.assertEqual(copied_key.stat().st_mode & 0o777, 0o600)

            # Passing the copied default key path reuses the cached public key without ensure_signing_key.
            with patch("tests._helpers.ensure_signing_key", side_effect=AssertionError("should reuse cached key")):
                _, pub2, fp2 = build_sample_catalog(work / "v2", version="0.2.0", signing_key=copied_key)
            self.assertEqual(fp2, cached_fp)
            self.assertEqual(pub2.read_bytes(), pub1.read_bytes())

            # Passing a distinct explicit signing_key path generates a separate keypair.
            custom_key = work / "custom" / "custom.pem"
            _, _, custom_fp = build_sample_catalog(work / "v3", signing_key=custom_key)
            self.assertTrue(custom_key.is_file())
            self.assertNotEqual(custom_fp, cached_fp)


if __name__ == "__main__":
    unittest.main()
