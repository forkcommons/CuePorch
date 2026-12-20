"""Trusted reverse-proxy client IP resolution and HTTP worker sizing."""

from ipaddress import ip_address, ip_network
import json
import os
from pathlib import Path

from flask import request


def app_version():
    """Return the CuePorch application version string."""
    pkg = Path(__file__).resolve().with_name("ui") / "package.json"
    try:
        data = json.loads(pkg.read_text(encoding="utf8"))
        version = data.get("version")
        if isinstance(version, str) and version.strip():
            return version.strip()
    except (OSError, ValueError):
        pass
    return "0.8.0"


def trusted_proxy_networks():
    """Return trusted reverse-proxy networks configured for this process."""
    networks = []
    for env_name in ("CUEPORCH_TRUSTED_PROXIES", "CUEPORCH_ANALYTICS_PROXIES"):
        raw = os.environ.get(env_name, "")
        for token in raw.split(","):
            entry = token.strip()
            if not entry:
                continue
            try:
                networks.append(ip_network(entry, strict=False))
            except ValueError:
                continue
    if os.environ.get("CUEPORCH_PUBLIC_URL", "").strip().startswith("https://"):
        networks.append(ip_network("127.0.0.1/32"))
        networks.append(ip_network("::1/128"))
    return tuple(networks)


def _ip_in_networks(address, networks):
    try:
        parsed = ip_address(address)
    except ValueError:
        return None
    for net in networks:
        if parsed in net:
            return parsed
    return None


def _forwarded_host_token(raw):
    host = raw.split(",", 1)[0].strip() if raw else ""
    if not host or any(c in host for c in "/?#@\\") or any(c.isspace() for c in host):
        return ""
    return host


def public_origin(configured=None, req=None):
    """Return canonical public origin from config, trusted proxy headers, or request host."""
    from library_analytics import source_origin

    raw = os.environ.get("CUEPORCH_PUBLIC_URL", "") if configured is None else configured
    normalized = source_origin(raw)
    if normalized != "Unknown":
        return normalized
    active_request = request if req is None else req
    peer = active_request.remote_addr or ""
    networks = trusted_proxy_networks()
    if networks and _ip_in_networks(peer, networks) is not None:
        proto_header = active_request.headers.get("X-Forwarded-Proto", "")
        proto = proto_header.split(",", 1)[0].strip().lower()
        host_header = active_request.headers.get("X-Forwarded-Host", "")
        host = _forwarded_host_token(host_header)
        if proto in ("http", "https"):
            candidate = host or ("" if host_header else active_request.host)
            if candidate:
                forwarded = source_origin(f"{proto}://{candidate}")
                if forwarded != "Unknown":
                    return forwarded
        elif host:
            scheme = "https" if active_request.is_secure else active_request.scheme
            forwarded = source_origin(f"{scheme}://{host}")
            if forwarded != "Unknown":
                return forwarded
    fallback = source_origin(active_request.host_url)
    return "" if fallback == "Unknown" else fallback


def client_ip(req=None):
    """Return the effective client IP for rate-limiting, honoring trusted X-Forwarded-For."""
    active_request = request if req is None else req
    peer = active_request.remote_addr or ""
    networks = trusted_proxy_networks()
    if not networks or _ip_in_networks(peer, networks) is None:
        return peer
    forwarded = active_request.headers.get("X-Forwarded-For", "")
    if not forwarded:
        return peer
    for part in reversed(forwarded.split(",")):
        candidate = part.strip()
        if not candidate:
            continue
        try:
            parsed = ip_address(candidate)
        except ValueError:
            continue
        if _ip_in_networks(candidate, networks) is None:
            return str(parsed)
    return peer


def http_threads(default=16):
    """Return bounded Waitress worker thread count from CUEPORCH_HTTP_THREADS."""
    raw = os.environ.get("CUEPORCH_HTTP_THREADS", "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(4, min(64, value))
