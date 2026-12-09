"""Tests for App Store Connect API preflight credential validation."""

import base64
import datetime
import email.utils
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import urllib.error

from validate_asc_credentials import (
    build_jwt,
    der_signature_to_raw,
    validate_key_and_ids,
    verify_asc_access,
)


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def _der_int(raw: bytes) -> bytes:
    trimmed = raw.lstrip(b"\x00") or b"\x00"
    if trimmed[0] & 0x80:
        trimmed = b"\x00" + trimmed
    return bytes([0x02, len(trimmed)]) + trimmed


def _raw_signature_to_der(raw: bytes) -> bytes:
    r_der = _der_int(raw[:32])
    s_der = _der_int(raw[32:])
    body = r_der + s_der
    return bytes([0x30, len(body)]) + body


class _FakeResponse:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class AscCredentialValidationTests(unittest.TestCase):
    def test_valid_p256_key_signs_verifiable_es256_jwt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key_path = root / "AuthKey.p8"
            pub_path = root / "pub.pem"
            subprocess.run(
                [
                    "openssl", "genpkey", "-algorithm", "EC",
                    "-pkeyopt", "ec_paramgen_curve:P-256", "-out", str(key_path),
                ],
                check=True, capture_output=True,
            )
            subprocess.run(
                ["openssl", "pkey", "-in", str(key_path), "-pubout", "-out", str(pub_path)],
                check=True, capture_output=True,
            )

            key_id, issuer_id = validate_key_and_ids(
                " 2X9R4HXF34\n", " 12345678-1234-1234-1234-1234567890AB ", key_path
            )
            self.assertEqual(key_id, "2X9R4HXF34")
            self.assertEqual(issuer_id, "12345678-1234-1234-1234-1234567890ab")

            token = build_jwt(key_id, issuer_id, key_path, now=1_700_000_000)
            parts = token.split(".")
            self.assertEqual(len(parts), 3)
            header = json.loads(_b64url_decode(parts[0]))
            payload = json.loads(_b64url_decode(parts[1]))
            self.assertEqual(header, {"alg": "ES256", "kid": "2X9R4HXF34", "typ": "JWT"})
            self.assertEqual(
                payload,
                {
                    "iss": "12345678-1234-1234-1234-1234567890ab",
                    "iat": 1_700_000_000,
                    "exp": 1_700_000_300,
                    "aud": "appstoreconnect-v1",
                },
            )

            raw_sig = _b64url_decode(parts[2])
            self.assertEqual(len(raw_sig), 64)
            sig_path = root / "sig.der"
            sig_path.write_bytes(_raw_signature_to_der(raw_sig))
            verify = subprocess.run(
                ["openssl", "dgst", "-sha256", "-verify", str(pub_path), "-signature", str(sig_path)],
                input=f"{parts[0]}.{parts[1]}".encode("ascii"),
                capture_output=True, check=False,
            )
            self.assertEqual(verify.returncode, 0, verify.stderr.decode())

    def test_der_signature_to_raw_handles_padding_and_rejects_malformed(self):
        r_padded = b"\x00" + (b"\x80" + b"\x11" * 31)
        s_short = b"\x22" * 30
        der = bytes([0x30, 2 + len(r_padded) + 2 + len(s_short), 0x02, len(r_padded)]) + r_padded + bytes([0x02, len(s_short)]) + s_short
        raw = der_signature_to_raw(der)
        self.assertEqual(len(raw), 64)
        self.assertEqual(raw[:32], b"\x80" + b"\x11" * 31)
        self.assertEqual(raw[32:], b"\x00\x00" + b"\x22" * 30)

        with self.assertRaises(ValueError):
            der_signature_to_raw(b"\x31\x00")
        with self.assertRaises(ValueError):
            der_signature_to_raw(der + b"\x00")

    def test_invalid_ids_or_non_ec_p256_keys_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ec_key = root / "ec.p8"
            subprocess.run(
                [
                    "openssl", "genpkey", "-algorithm", "EC",
                    "-pkeyopt", "ec_paramgen_curve:P-256", "-out", str(ec_key),
                ],
                check=True, capture_output=True,
            )
            rsa_key = root / "rsa.p8"
            subprocess.run(
                ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(rsa_key)],
                check=True, capture_output=True,
            )
            garbage_key = root / "bad.p8"
            garbage_key.write_text("not a key", encoding="utf-8")

            cases = (
                ("not-a-key-id", "12345678-1234-1234-1234-1234567890ab", ec_key, "ASC_KEY_ID"),
                ("2X9R4HXF34", "not-a-uuid", ec_key, "ASC_ISSUER_ID"),
                ("2X9R4HXF34", "12345678-1234-1234-1234-1234567890ab", root / "missing.p8", "missing or empty"),
                ("2X9R4HXF34", "12345678-1234-1234-1234-1234567890ab", garbage_key, "PEM private key"),
                ("2X9R4HXF34", "12345678-1234-1234-1234-1234567890ab", rsa_key, "P-256"),
            )
            for key_id, issuer_id, path, pattern in cases:
                with self.subTest(pattern=pattern):
                    with self.assertRaisesRegex(ValueError, pattern):
                        validate_key_and_ids(key_id, issuer_id, path)

    def test_verify_asc_access_handles_success_missing_app_and_auth_errors(self):
        app = verify_asc_access(
            "jwt",
            "com.example.app",
            opener=lambda req, timeout=15: _FakeResponse(
                {"data": [{"id": "1", "attributes": {"name": "Example"}}]}
            ),
        )
        self.assertEqual(app["id"], "1")

        with self.assertRaisesRegex(ValueError, "no app record was found"):
            verify_asc_access(
                "jwt",
                "com.example.app",
                opener=lambda req, timeout=15: _FakeResponse({"data": []}),
            )

        calls = 0
        skewed_date = email.utils.format_datetime(
            datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=2)
        )

        def unauthorized_opener(req, timeout=15):
            nonlocal calls
            calls += 1
            body = json.dumps({
                "errors": [{
                    "status": "401",
                    "code": "NOT_AUTHORIZED",
                    "title": "Authentication credentials are missing or invalid.",
                }]
            }).encode("utf-8")
            raise urllib.error.HTTPError(
                req.full_url, 401, "Unauthorized", {"Date": skewed_date}, BytesIO(body)
            )

        with self.assertRaisesRegex(ValueError, "HTTP 401.*NOT_AUTHORIZED.*clock skew"):
            verify_asc_access("jwt", "com.example.app", opener=unauthorized_opener, retry_delay=0)
        self.assertEqual(calls, 1)

    def test_verify_asc_access_retries_transient_errors(self):
        attempts = 0

        def flaky_opener(req, timeout=15):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise urllib.error.HTTPError(req.full_url, 503, "Unavailable", {}, BytesIO(b"{}"))
            return _FakeResponse({"data": [{"id": "42", "attributes": {"name": "Plaza"}}]})

        app = verify_asc_access("jwt", "com.example.app", opener=flaky_opener, retry_delay=0)
        self.assertEqual(app["id"], "42")
        self.assertEqual(attempts, 2)

        net_attempts = 0

        def down_opener(req, timeout=15):
            nonlocal net_attempts
            net_attempts += 1
            raise urllib.error.URLError("timed out")

        with self.assertRaisesRegex(ValueError, "Could not reach App Store Connect API"):
            verify_asc_access(
                "jwt", "com.example.app", opener=down_opener, max_attempts=2, retry_delay=0
            )
        self.assertEqual(net_attempts, 2)


if __name__ == "__main__":
    unittest.main()
