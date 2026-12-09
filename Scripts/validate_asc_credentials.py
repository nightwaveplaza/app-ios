"""Validate App Store Connect API credentials before starting an archive."""

import base64
import datetime
import email.utils
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

ASC_API_BASE = "https://api.appstoreconnect.apple.com"
JWT_TTL_SECONDS = 300
RETRYABLE_HTTP_STATUSES = {429, 500, 502, 503, 504}


def base64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _read_der_length(data: bytes, offset: int) -> tuple[int, int]:
    if offset >= len(data):
        raise ValueError("Truncated DER signature")
    first = data[offset]
    offset += 1
    if first < 0x80:
        return first, offset
    num_bytes = first & 0x7F
    if num_bytes == 0 or offset + num_bytes > len(data):
        raise ValueError("Invalid DER length encoding")
    length = int.from_bytes(data[offset:offset + num_bytes], "big")
    return length, offset + num_bytes


def _read_der_integer(data: bytes, offset: int, coordinate_size: int) -> tuple[bytes, int]:
    if offset >= len(data) or data[offset] != 0x02:
        raise ValueError("Expected DER INTEGER in ECDSA signature")
    length, offset = _read_der_length(data, offset + 1)
    end = offset + length
    if length == 0 or end > len(data):
        raise ValueError("Invalid DER INTEGER length")
    value = data[offset:end].lstrip(b"\x00")
    if len(value) > coordinate_size:
        raise ValueError("ECDSA coordinate exceeds P-256 size")
    return value.rjust(coordinate_size, b"\x00"), end


def der_signature_to_raw(der: bytes, coordinate_size: int = 32) -> bytes:
    """Convert an OpenSSL ASN.1 DER ECDSA signature into raw JWS r||s bytes."""
    if not der or der[0] != 0x30:
        raise ValueError("Expected DER SEQUENCE for ECDSA signature")
    seq_len, offset = _read_der_length(der, 1)
    if offset + seq_len != len(der):
        raise ValueError("Unexpected trailing bytes in DER signature")
    r_bytes, offset = _read_der_integer(der, offset, coordinate_size)
    s_bytes, offset = _read_der_integer(der, offset, coordinate_size)
    if offset != len(der):
        raise ValueError("Unexpected extra elements in DER signature")
    return r_bytes + s_bytes


def validate_key_and_ids(key_id: str, issuer_id: str, key_path: Path) -> tuple[str, str]:
    """Verify ASC key ID, issuer UUID, and EC P-256 private key format."""
    cleaned_key_id = key_id.strip()
    cleaned_issuer_id = issuer_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9]{6,20}", cleaned_key_id):
        raise ValueError("ASC_KEY_ID must be a short alphanumeric Key ID from App Store Connect")
    try:
        parsed_issuer = str(uuid.UUID(cleaned_issuer_id))
    except (ValueError, AttributeError) as error:
        raise ValueError("ASC_ISSUER_ID must be a valid UUID from App Store Connect") from error
    if not key_path.is_file() or key_path.stat().st_size == 0:
        raise ValueError("Decoded AuthKey.p8 file is missing or empty")
    pem_text = key_path.read_text(encoding="utf-8", errors="replace")
    if "PRIVATE KEY-----" not in pem_text:
        raise ValueError("ASC_PRIVATE_KEY_BASE64 did not decode to a PEM private key")
    result = subprocess.run(
        ["openssl", "pkey", "-in", str(key_path), "-noout", "-text"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"OpenSSL could not read AuthKey.p8: {result.stderr.strip() or 'invalid key'}")
    if "prime256v1" not in result.stdout and "P-256" not in result.stdout:
        raise ValueError("AuthKey.p8 must be an EC P-256 private key downloaded from App Store Connect")
    return cleaned_key_id, parsed_issuer


def build_jwt(key_id: str, issuer_id: str, key_path: Path, now: int | None = None) -> str:
    """Create a short-lived ES256 JWT for App Store Connect API authentication."""
    issued_at = int(time.time()) if now is None else now
    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    payload = {
        "iss": issuer_id,
        "iat": issued_at,
        "exp": issued_at + JWT_TTL_SECONDS,
        "aud": "appstoreconnect-v1",
    }
    signing_input = ".".join(
        base64url_encode(json.dumps(part, separators=(",", ":")).encode("utf-8"))
        for part in (header, payload)
    )
    signed = subprocess.run(
        ["openssl", "dgst", "-sha256", "-sign", str(key_path)],
        input=signing_input.encode("ascii"),
        capture_output=True, check=False,
    )
    if signed.returncode != 0:
        stderr = signed.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"Failed to sign App Store Connect JWT: {stderr or 'openssl dgst failed'}")
    raw_sig = der_signature_to_raw(signed.stdout)
    return f"{signing_input}.{base64url_encode(raw_sig)}"


def _format_http_error(error: urllib.error.HTTPError, body_text: str) -> str:
    details = []
    try:
        parsed = json.loads(body_text)
        for item in parsed.get("errors", []):
            code = item.get("code", "")
            title = item.get("title", "")
            detail = item.get("detail", "")
            parts = [part for part in (code, title, detail) if part]
            if parts:
                details.append(" - ".join(parts))
    except json.JSONDecodeError:
        pass

    message = f"App Store Connect API returned HTTP {error.code}"
    if details:
        message = f"{message}: {'; '.join(details)}"

    server_date = error.headers.get("Date") if error.headers else None
    if server_date:
        try:
            remote_dt = email.utils.parsedate_to_datetime(server_date).astimezone(datetime.timezone.utc)
            local_dt = datetime.datetime.now(datetime.timezone.utc)
            skew = abs((local_dt - remote_dt).total_seconds())
            if skew > 60:
                message = f"{message} (clock skew vs Apple server: {int(skew)}s)"
        except (TypeError, ValueError):
            pass

    if error.code == 401:
        message = (
            f"{message}. Verify ASC_KEY_ID, ASC_ISSUER_ID, ASC_PRIVATE_KEY_BASE64, "
            "and confirm the key is active in App Store Connect"
        )
    elif error.code == 403:
        message = (
            f"{message}. Verify the API key role (Admin/App Manager/Developer) "
            "and pending App Store Connect agreements"
        )
    return message


def verify_asc_access(
    jwt: str,
    bundle_id: str,
    opener=urllib.request.urlopen,
    api_base: str = ASC_API_BASE,
    max_attempts: int = 3,
    retry_delay: float = 2.0,
) -> dict:
    """Verify the App Store Connect JWT can query the target app record."""
    query = urllib.parse.urlencode({"filter[bundleId]": bundle_id, "limit": "1"})
    url = f"{api_base.rstrip('/')}/v1/apps?{query}"
    headers = {"Authorization": f"Bearer {jwt}", "Accept": "application/json"}

    for attempt in range(1, max_attempts + 1):
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with opener(request, timeout=15) as response:
                payload = json.loads(response.read().decode("utf-8"))
            apps = payload.get("data") or []
            if not apps:
                raise ValueError(
                    f"App Store Connect API key authenticated, but no app record was found for {bundle_id}"
                )
            return apps[0]
        except urllib.error.HTTPError as error:
            try:
                body_text = error.read().decode("utf-8", errors="replace")
                if error.code in RETRYABLE_HTTP_STATUSES and attempt < max_attempts:
                    time.sleep(retry_delay * attempt)
                    continue
                raise ValueError(_format_http_error(error, body_text)) from error
            finally:
                error.close()
        except (urllib.error.URLError, TimeoutError) as error:
            if attempt < max_attempts:
                time.sleep(retry_delay * attempt)
                continue
            raise ValueError(f"Could not reach App Store Connect API: {error}") from error


def main() -> None:
    directory = Path(os.environ["SIGNING_DIR"])
    key_path = directory / "AuthKey.p8"
    bundle_id = os.environ["BUNDLE_ID"]
    try:
        key_id, issuer_id = validate_key_and_ids(
            os.environ["ASC_KEY_ID"], os.environ["ASC_ISSUER_ID"], key_path
        )
        jwt = build_jwt(key_id, issuer_id, key_path)
        app = verify_asc_access(jwt, bundle_id)
    except (ValueError, KeyError) as error:
        raise SystemExit(f"App Store Connect preflight failed: {error}") from error
    app_name = app.get("attributes", {}).get("name") or bundle_id
    print(f"Validated App Store Connect API key {key_id} for {app_name} ({bundle_id})", file=sys.stderr)


if __name__ == "__main__":
    main()
