"""Serve complete CuePorch live segments from a site-local memory cache."""

import argparse
from contextlib import contextmanager
import hmac
import os
import re
from time import monotonic
from urllib.parse import urlsplit

from flask import Flask, Response, abort, request
import requests
from urllib3.exceptions import HTTPError

from event_media import (FORMATS, LIVE_CACHE_SEGMENT_BYTES, LIVE_CACHE_TTL, LIVE_FILE,
                         RELAY_TOKEN, Gateway, LiveRepresentation, cached_media)
import network_runtime


PREFIX = "/lan-event-media"
TOKEN_HEADER = "X-CuePorch-Lan-Token"
GROUP_HEADER = "X-CuePorch-Lan-Group"
SCOPE_HEADER = "X-CuePorch-Lan-Version"
LEASE_HEADER = "X-CuePorch-Lan-Lease"
FORWARD_REQUEST = ("Cookie", "Authorization", "Referer", "Origin", "Range", "If-Range")
FORWARD_RESPONSE = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges")
TICKET = re.compile(r"[.A-Za-z0-9_-]{30,1024}")


def trusted_request(request, token):
    supplied = request.headers.get(TOKEN_HEADER, "")
    return bool(token and hmac.compare_digest(token.encode(), supplied.encode()))


def origin_url(value):
    origin = urlsplit(value)
    loopback = origin.hostname in ("localhost", "127.0.0.1", "::1")
    if (not origin.hostname or origin.username is not None or origin.password is not None
            or origin.path not in ("", "/") or origin.query or origin.fragment
            or not (origin.scheme == "https" or (origin.scheme == "http" and loopback))):
        raise ValueError("Configure the central CuePorch HTTPS origin or a local rehearsal origin.")
    return value.rstrip("/")


def representation(upstream, started):
    scope = upstream.headers.get(SCOPE_HEADER, "")
    if (upstream.status_code != 200 or not RELAY_TOKEN.fullmatch(scope)
            or upstream.headers.get("Content-Type", "").split(";")[0] != FORMATS["ts"]
            or upstream.headers.get("Content-Encoding", "identity").lower() != "identity"
            or upstream.headers.get("Content-Range")):
        return None
    try:
        length = int(upstream.headers["Content-Length"])
        ttl = int(upstream.headers[LEASE_HEADER])
    except (KeyError, ValueError):
        return None
    expires = started + min(LIVE_CACHE_TTL, ttl)
    if not (0 < length <= LIVE_CACHE_SEGMENT_BYTES and expires > monotonic()):
        return None
    return LiveRepresentation(scope, expires, length, b"", upstream.headers.get("Accept-Ranges", ""))


def create_app(origin, token):
    origin = origin_url(origin)
    if not token or not RELAY_TOKEN.fullmatch(token):
        raise ValueError("Configure a dedicated random LAN edge credential.")
    app = Flask(__name__)
    cache = Gateway()

    @app.after_request
    def private(response):
        response.cache_control.private = True
        response.cache_control.no_store = True
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @contextmanager
    def upstream(method, path):
        headers = {name: request.headers[name] for name in FORWARD_REQUEST if name in request.headers}
        headers.update({TOKEN_HEADER: token, "Accept-Encoding": "identity"})
        with requests.Session() as session:
            session.trust_env = False
            started = monotonic()
            with session.request(method, origin + path, headers=headers, allow_redirects=False,
                                 stream=True, timeout=(2, 8)) as response:
                yield response, started

    def forward(path):
        # Keep the source response open until the downstream response is closed.
        lease = upstream("GET", path)
        source, started = lease.__enter__()
        try:
            if 300 <= source.status_code < 400:
                abort(502)
            cached = None if request.headers.get("Range") else representation(source, started)
            if cached:
                data = source.raw.read(cached.length + 1)
                if len(data) != cached.length:
                    abort(502)
                if cached.expires > monotonic():
                    cache.live_cache_put(cached.version, cached, data)
                response = cached_media(data, cached)
            else:
                response = Response(source.iter_content(64 * 1024), status=source.status_code,
                                    headers={name: source.headers[name] for name in FORWARD_RESPONSE
                                             if name in source.headers})
        except BaseException:
            lease.__exit__(None, None, None)
            raise
        response.call_on_close(lambda: lease.__exit__(None, None, None))
        return response

    def authorize(path):
        with upstream("HEAD", path) as (source, started):
            if source.status_code not in (200, 204):
                abort(source.status_code if source.status_code in (403, 404) else 502)
            return source.headers.get(GROUP_HEADER, ""), representation(source, started)

    def hit(current):
        if current and (entry := cache.live_cache_get(current.version)):
            _, data = entry
            if len(data) == current.length:
                return cached_media(data, current)
        return None

    @app.get(PREFIX + "/<ticket>/<filename>")
    def get_segment(ticket, filename):
        if (not filename.endswith(".ts") or not LIVE_FILE.fullmatch(filename)
                or not TICKET.fullmatch(ticket) or request.query_string):
            abort(404)
        path = f"{PREFIX}/{ticket}/{filename}"
        try:
            if request.method == "HEAD":
                with upstream("HEAD", path) as (source, _):
                    return Response(status=source.status_code,
                                    headers={name: source.headers[name] for name in FORWARD_RESPONSE
                                             if name in source.headers})
            if request.headers.get("Range"):
                return forward(path)
            group, current = authorize(path)
            if response := hit(current):
                return response
            if not RELAY_TOKEN.fullmatch(group):
                return forward(path)
            lock = cache.fill_locks[hash(group) % len(cache.fill_locks)]
            if not lock.acquire(timeout=2):
                return forward(path)
            try:
                _, current = authorize(path)
                return hit(current) or forward(path)
            finally:
                lock.release()
        except (OSError, requests.RequestException, HTTPError):
            abort(503)

    return app


def main(argv=None):
    from waitress import serve

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=19002)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    serve(create_app(os.environ["CUEPORCH_LAN_EDGE_ORIGIN"], os.environ["CUEPORCH_LAN_EDGE_TOKEN"]),
          host="127.0.0.1", port=args.port,
          threads=network_runtime.http_threads(default=8))


if __name__ == "__main__":
    main()
