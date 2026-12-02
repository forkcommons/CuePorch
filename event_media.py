"""Surface revocable private PeerTube HLS under the CuePorch viewer origin."""

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
import os
import re
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from flask import Response, send_file
import requests
from werkzeug.http import parse_cache_control_header

import event_peer


HLS_PREFIXES = (
    "/static/streaming-playlists/hls/private/",
    "/object-storage-proxy/streaming-playlists/hls/private/",
    "/static/streaming-playlists/hls/",
)
HLS_FILE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,250}\.(?:m3u8|m4s|mp4|ts|aac|vtt)")
LIVE_FILE = re.compile(r"(?:master|\d+)\.m3u8|\d+-\d+\.ts")
MANIFEST_URI = re.compile(r'\bURI="([^"\r\n]+)"')
RANGE = re.compile(r"bytes=(?:\d+-\d*|-\d+)")
STRONG_ETAG = re.compile(r'"[!#-~]{1,200}"')
LIVE_CACHE_TTL = 5
LIVE_CACHE_BYTES = 32 * 1024 * 1024
LIVE_CACHE_ITEMS = 128
LIVE_CACHE_FILL_SLOTS = 16
LIVE_CACHE_SEGMENT_BYTES = 2 * 1024 * 1024
PARENT_ENDPOINT = "/internal/live-segment"
PARENT_RESPONSE = "X-CuePorch-Live-Parent"
RELAY_TOKEN = re.compile(r"[a-zA-Z0-9_-]{43,128}")
FORMATS = {
    "m3u8": "application/vnd.apple.mpegurl",
    "m4s": "video/iso.segment",
    "mp4": "video/mp4",
    "ts": "video/mp2t",
    "aac": "audio/aac",
    "vtt": "text/vtt",
}


def root_path(origin, url, remote, protected=True):
    parts = urlsplit(url)
    host = urlsplit(origin)
    if parts.netloc != host.netloc or parts.scheme != host.scheme or parts.query or parts.fragment:
        raise ValueError("A connected host must serve the protected playlist.")
    directory, _, name = parts.path.rpartition("/")
    prefixes = HLS_PREFIXES[:2] if protected else HLS_PREFIXES[2:]
    if directory + "/" not in {prefix + remote + "/" for prefix in prefixes} or not HLS_FILE.fullmatch(name):
        raise ValueError("The protected playlist must belong to this occurrence.")
    return directory, name


def manifest_text(payload):
    """Validate PeerTube's relative manifest references for scoped gateway routing."""
    content = payload.decode("utf-8")
    if not content.startswith("#EXTM3U"):
        raise ValueError("PeerTube returned an invalid playlist.")
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        files = MANIFEST_URI.findall(line) if line.startswith("#") else [line]
        if any(not HLS_FILE.fullmatch(name) for name in files):
            raise ValueError("PeerTube returned a playlist outside this occurrence.")
    return content


def local_hls(directory, filename, manifests=("0.m3u8",), playlist_limit=256 * 1024):
    if filename in manifests:
        with (directory / filename).open("rb") as playlist:
            payload = playlist.read(playlist_limit + 1)
        if len(payload) > playlist_limit:
            raise ValueError("The local playlist is too large.")
        response = Response(manifest_text(payload), mimetype=FORMATS["m3u8"])
    elif LIVE_FILE.fullmatch(filename) and filename.endswith(".ts"):
        response = send_file(directory / filename, mimetype=FORMATS["ts"], conditional=True, etag=False)
        response.direct_passthrough = False
    else:
        raise ValueError("Unrecognized local video resource.")
    response.cache_control.no_store = True
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def dash_hls(resource):
    if isinstance(resource, str):
        response = Response(manifest_text(resource.encode("ascii")), mimetype=FORMATS["m3u8"])
    else:
        response = send_file(resource, mimetype=FORMATS["m4s"], conditional=True, etag=False)
        response.direct_passthrough = False
    response.cache_control.no_store = True
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@dataclass(frozen=True)
class LiveRepresentation:
    version: str
    expires: float
    length: int
    authorization: bytes
    ranges: str


def live_representation(response, started):
    """Require the trusted origin to identify a representation and promise it stays fresh."""
    headers = response.headers
    control = parse_cache_control_header(headers.get("Cache-Control"))
    tag = headers.get("ETag", "")
    if (response.status_code != 200 or not STRONG_ETAG.fullmatch(tag) or
            not {"public", "immutable"} <= control.keys() or
            {"private", "no-cache", "no-store"} & control.keys() or
            any(headers.get(name) for name in ("Vary", "Set-Cookie", "Content-Range", "Transfer-Encoding")) or
            headers.get("Content-Encoding", "identity").lower() != "identity"):
        return None
    try:
        length = int(headers["Content-Length"])
        freshness = int(control["max-age"])
        if "s-maxage" in control:
            freshness = min(freshness, int(control["s-maxage"]))
        age = int(headers.get("Age", 0))
        if "Date" in headers:
            stamp = parsedate_to_datetime(headers["Date"])
            age = max(age, (datetime.now(timezone.utc) - stamp).total_seconds())
        authorization = response.request.headers["Authorization"]
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return None
    expires = started + min(LIVE_CACHE_TTL, freshness - max(0, age))
    if 0 < length <= LIVE_CACHE_SEGMENT_BYTES and expires > monotonic():
        return LiveRepresentation(tag, expires, length, sha256(authorization.encode()).digest(),
                                  headers.get("Accept-Ranges", ""))
    return None


def cached_media(data, representation):
    result = Response(data, mimetype=FORMATS["ts"])
    if representation.ranges:
        result.headers["Accept-Ranges"] = representation.ranges
    result.cache_control.no_store = True
    result.headers["X-Content-Type-Options"] = "nosniff"
    result._live_representation = representation
    return result


def relay_token(name, operator):
    token = os.environ.get(name)
    if token is not None and (not RELAY_TOKEN.fullmatch(token) or token == operator):
        raise ValueError(f"{name} must be a dedicated random live relay credential.")
    return token


def delivery_scope(scope, origin, remote, gateway, filename):
    key = (*scope, origin, remote, gateway, filename)
    return sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()


class SegmentParent:
    def __init__(self, address, token):
        origin = urlsplit(address)
        if (not origin.hostname or origin.username is not None or origin.password is not None
                or origin.path not in ("", "/")
                or origin.query or origin.fragment
                or (origin.scheme != "https" and not
                    (origin.scheme == "http" and origin.hostname in ("127.0.0.1", "::1", "localhost")))):
            raise ValueError("The live segment parent needs an HTTPS origin or a loopback test origin.")
        self.address = address.rstrip("/") + PARENT_ENDPOINT
        self.token = token

    @classmethod
    def configured(cls, operator):
        address = os.environ.get("CUEPORCH_LIVE_SEGMENT_PARENT")
        if not address:
            return None
        token = relay_token("CUEPORCH_LIVE_SEGMENT_PARENT_TOKEN", operator)
        if not token:
            raise ValueError("The live segment parent needs a dedicated parent token.")
        return cls(address, token)

    def read(self, scope, origin, remote, gateway, filename):
        request_body = dict(event=scope[0], revision=scope[1], opens=scope[2], gateway=gateway, filename=filename,
                            scope=delivery_scope(scope, origin, remote, gateway, filename))
        session = requests.Session()
        session.trust_env = False
        try:
            response = session.post(self.address, json=request_body, allow_redirects=False, stream=True,
                                    headers={"Authorization": "Bearer " + self.token, "Accept-Encoding": "identity"},
                                    timeout=(1, 3))
        except requests.RequestException:
            session.close()
            return None
        if (response.status_code == 200 and response.headers.get(PARENT_RESPONSE) == "1"
                and response.headers.get("Content-Type", "").split(";")[0] == FORMATS["ts"]
                and response.headers.get("Content-Encoding", "identity").lower() == "identity"):
            result = Response(response.iter_content(chunk_size=64 * 1024), mimetype=FORMATS["ts"])
            for header in ("Content-Length", "Accept-Ranges"):
                if header in response.headers:
                    result.headers[header] = response.headers[header]
            result.call_on_close(response.close)
            result.call_on_close(session.close)
            return result
        response.close()
        session.close()
        if response.status_code in (401, 403, 409):
            raise ValueError("The live segment parent refused this occurrence.")
        return None


class Gateway:
    def __init__(self):
        self.live_cache = OrderedDict()
        self.live_cache_bytes = 0
        self.cache_lock = Lock()
        self.fill_locks = tuple(Lock() for _ in range(LIVE_CACHE_FILL_SLOTS))

    def live_cache_get(self, key):
        with self.cache_lock:
            entry = self.live_cache.get(key)
            if entry is not None:
                representation, data = entry
                if representation.expires <= monotonic():
                    self.live_cache_bytes -= len(data)
                    del self.live_cache[key]
                    return None
                self.live_cache.move_to_end(key)
            return entry

    def live_cache_put(self, key, representation, data):
        with self.cache_lock:
            previous = self.live_cache.pop(key, None)
            if previous:
                self.live_cache_bytes -= len(previous[1])
            self.live_cache[key] = representation, data
            self.live_cache_bytes += len(data)
            while self.live_cache_bytes > LIVE_CACHE_BYTES or len(self.live_cache) > LIVE_CACHE_ITEMS:
                _, (_, evicted) = self.live_cache.popitem(last=False)
                self.live_cache_bytes -= len(evicted)

    def active_representation(self, key, origin):
        entry = self.live_cache_get(key)
        if entry:
            representation, _ = entry
            if representation.authorization == sha256(event_peer.authorization(origin).encode()).digest():
                return representation
        return None

    def protected_live_segment(self, scope, origin, remote, gateway, filename, authorize):
        # The epoch includes the CuePorch event revision and occurrence clock. The
        # origin's validator is only reusable while its immutable lease is fresh.
        key = (*scope, origin, remote, gateway, filename)

        def hit():
            entry = self.live_cache_get(key)
            if entry:
                representation, data = entry
                if representation.authorization == sha256(event_peer.authorization(origin).encode()).digest():
                    authorize()
                    if representation.expires > monotonic():
                        return cached_media(data, representation)
            return None

        if response := hit():
            return response
        lock = self.fill_locks[hash(key) % len(self.fill_locks)]
        if not lock.acquire(timeout=2):
            authorize()
            return self.media(origin, remote, gateway, filename, None)
        try:
            if response := hit():
                return response
            authorize()
            response = self.media(origin, remote, gateway, filename, None)
            representation = getattr(response, "_live_representation", None)
            if representation is None:
                return response
            with response:
                data = response.get_data()
            if len(data) != representation.length:
                raise ValueError("The protected segment was incomplete.")
            authorize()
            if representation.expires > monotonic():
                self.live_cache_put(key, representation, data)
            return cached_media(data, representation)
        finally:
            lock.release()

    def read(self, origin, path, byte_range=None, stream=False):
        headers = {"Authorization": event_peer.authorization(origin), "Accept-Encoding": "identity"}
        if byte_range:
            if not RANGE.fullmatch(byte_range):
                raise ValueError("Invalid media byte range.")
            headers["Range"] = byte_range
        response = requests.get(origin + path, headers=headers, allow_redirects=False, timeout=(3, 10), stream=stream)
        if response.status_code == 401:
            event_peer.expire_authorization(headers["Authorization"])
        if response.status_code not in (200, 206):
            response.close()
            raise ValueError("The protected video resource is unavailable.")
        return response

    def metadata(self, origin, remote):
        with self.read(origin, "/api/v1/videos/" + remote) as response:
            return response.json()

    def media(self, origin, remote, gateway, filename, byte_range):
        if not HLS_FILE.fullmatch(filename):
            raise ValueError("Unrecognized video resource.")
        suffix = filename.rsplit(".", 1)[-1]
        upstream = HLS_PREFIXES[gateway] + remote + "/" + filename
        started = monotonic()
        response = self.read(origin, upstream, byte_range if suffix != "m3u8" else None, stream=True)
        if suffix == "m3u8":
            with response:
                sample = response.raw.read(2 * 1024 * 1024 + 1)
                if len(sample) > 2 * 1024 * 1024:
                    raise ValueError("The protected playlist is too large.")
                result = Response(manifest_text(sample), mimetype=FORMATS[suffix])
        else:
            result = Response(response.iter_content(chunk_size=64 * 1024), status=response.status_code,
                              mimetype=FORMATS[suffix])
            for header in ("Content-Range", "Content-Length", "Accept-Ranges"):
                if header in response.headers:
                    result.headers[header] = response.headers[header]
            result.call_on_close(response.close)
            if suffix == "ts" and not byte_range:
                result._live_representation = live_representation(response, started)
        result.cache_control.no_store = True
        result.headers["X-Content-Type-Options"] = "nosniff"
        return result
