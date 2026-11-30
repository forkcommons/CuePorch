"""Widevine provisioning and the shared HTTPS contract for CENC license proxies."""

from base64 import b64decode
from binascii import Error as Base64Error
from http.client import HTTPSConnection, HTTPException
import re
import ssl
from urllib.parse import urlsplit
from uuid import UUID

from protected_dash_media import atoms, uint


SYSTEM = UUID("edef8ba9-79d6-4ace-a3c8-27dcd51d21ed")
KEY_SYSTEM = "com.widevine.alpha"
CHALLENGE_LIMIT = 64 * 1024
LICENSE_LIMIT = 256 * 1024
PSSH_LIMIT = 4096
OCTETS = "application/octet-stream"
BEARER = re.compile(r"[A-Za-z0-9._~+/-]{1,2048}={0,2}")


def endpoint(value):
    if (not isinstance(value, str) or len(value) > 2048 or not value.isascii()
            or any(ord(char) <= 32 for char in value)):
        raise ValueError("Set a fixed HTTPS DRM license proxy URL.")
    url = urlsplit(value)
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
            or url.query or url.fragment or not url.path.startswith("/") or url.path.startswith("//")
            or "\\" in value):
        raise ValueError("Set a fixed HTTPS DRM license proxy URL.")
    return url.hostname, url.port or 443, url.path


def provisioning_inputs(payload, additional=()):
    if not isinstance(payload, dict) or set(payload) != {"kid", "key", "bearer", "source", *additional}:
        raise ValueError("Invalid DRM provisioning fields.")
    if (not isinstance(payload["kid"], str) or not isinstance(payload["key"], str)
            or not re.fullmatch(r"[a-fA-F0-9]{32}", payload["key"])
            or not isinstance(payload["bearer"], str) or not BEARER.fullmatch(payload["bearer"])):
        raise ValueError("Invalid DRM provisioning data.")
    return UUID(payload["kid"]).bytes, bytes.fromhex(payload["key"]), payload["bearer"].encode("ascii")


def provisioning(payload):
    kid, key, bearer = provisioning_inputs(payload, ("pssh",))
    if not isinstance(payload["pssh"], str) or len(payload["pssh"]) > 2 * PSSH_LIMIT:
        raise ValueError("Invalid Widevine PSSH.")
    try:
        pssh = b64decode(payload["pssh"], validate=True)
    except Base64Error:
        raise ValueError("Invalid Widevine PSSH.") from None
    boxes = list(atoms(pssh))
    if len(pssh) > PSSH_LIMIT or len(boxes) != 1 or boxes[0][0] != b"pssh":
        raise ValueError("Supply one Widevine PSSH box.")
    body = boxes[0][1]
    if len(body) < 24 or body[1:4] != bytes(3) or body[4:20] != SYSTEM.bytes:
        raise ValueError("Supply one Widevine PSSH box.")
    offset = 20
    if body[0] == 1:
        if uint(body, offset) != 1 or body[24:40] != kid:
            raise ValueError("The Widevine PSSH KID must match the retained cut.")
        offset = 40
    if body[0] not in (0, 1) or uint(body, offset) != len(body) - offset - 4 or len(body) <= offset + 4:
        raise ValueError("Invalid Widevine PSSH data.")
    return kid, key, pssh, bearer


def exchange(url, kid, bearer, challenge):
    host, port, path = endpoint(url)
    connection = HTTPSConnection(host, port, timeout=6, context=ssl.create_default_context())
    try:
        connection.request("POST", path, body=challenge, headers={
            "Content-Type": OCTETS, "Accept": OCTETS,
            "Authorization": "Bearer " + bearer.decode("ascii"),
            "X-CuePorch-Key-ID": str(UUID(bytes=kid)),
        })
        response = connection.getresponse()
        if (response.status != 200 or response.headers.get_content_type() != OCTETS
                or (response.length is not None and not 0 < response.length <= LICENSE_LIMIT)):
            return None
        license_data = response.read(LICENSE_LIMIT + 1)
        if 0 < len(license_data) <= LICENSE_LIMIT:
            return license_data
    except (OSError, HTTPException):
        return None
    finally:
        connection.close()
    return None
