"""Stress concurrent live captions, 120 registrants and a seven-guest studio room.

Provides partial evidence for checklist rows 15.04, 15.05 and 15.08, not full
sign-off. Covered here: short local FFmpeg HLS fixtures, two caption feeds,
120 API registrations with join/share/playback/attendance/Q&A, protected HLS
gateway delivery, a seven-guest studio room with admission/signaling/stage
state, scene revision conflict handling, cross-event isolation and teardown
leaks. Not covered here: two-hour soak or encoder-license workflows, external
ingest, browser decode or real WebRTC media, simulcast/health/DVR/simulive,
cards/CTA/lead capture/marketing handoffs, scoped or revoked service
credentials, advanced latency modes, recovery/replay, RTMP/SRT backup, or
large-network evidence.
"""

import csv
import ctypes
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from time import perf_counter
from urllib.parse import urljoin, urlsplit

import pytest
import requests
from werkzeug.serving import make_server

import event_analytics
import event_captions
import event_peer
import event_replay_captions
import institution
from institution import create_app
from subtitles import formatted
from test_drive_import import QuietHandler, service_worker


FIXTURE_ORIGIN_AUTH = "Bearer fixture-origin-credential"
DEFAULT_WORKERS = 24
DEFAULT_RSS_DELTA_MB = 256.0
CAPTION_BATCHES = 40
CAPTION_CUES_PER_BATCH = 3
REGISTRANT_COUNT = 120
GUEST_COUNT = 7


P95_BUDGETS_MS = {
    "event_setup": 5_000,
    "caption_post": 10_000,
    "caption_viewer": 5_000,
    "stream_hls": 10_000,
    "registration_post": 12_000,
    "attendee_join": 15_000,
    "watch_get": 10_000,
    "share_post": 15_000,
    "playback_post": 15_000,
    "qa_session": 5_000,
    "qa_post": 5_000,
    "attendee_hls": 15_000,
    "roster_get": 5_000,
    "csv_export": 5_000,
    "attendance_get": 5_000,
    "analytics_get": 5_000,
    "qa_overview": 5_000,
    "speaker_invite": 5_000,
    "guest_join": 5_000,
    "speaker_admit": 5_000,
    "guest_offer": 5_000,
    "host_signal": 5_000,
    "guest_state": 5_000,
    "stage_switch": 5_000,
    "scene_get": 5_000,
    "scene_save": 5_000,
    "studio_page": 5_000,
    "isolation_get": 5_000,
    "isolation_probe": 5_000,
}


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _LogCollector(logging.Handler):
    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self.messages = []

    def emit(self, record):
        with self._lock:
            self.messages.append(self.format(record))

    def lock_errors(self):
        with self._lock:
            return [
                message for message in self.messages
                if any(marker in message.lower() for marker in (
                    "sqlite_busy", "database is locked", "database table is locked",
                ))
            ]


class _Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self.timings = defaultdict(list)
        self.statuses = Counter()

    def record(self, operation, seconds, status):
        with self._lock:
            self.timings[operation].append(round(seconds * 1000, 3))
            self.statuses[status] += 1

    def snapshot(self):
        with self._lock:
            return {key: list(values) for key, values in self.timings.items()}, dict(self.statuses)


class _OriginServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, streams):
        super().__init__(("127.0.0.1", 0), _OriginHandler)
        self.streams = streams
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self._lock = threading.Lock()
        self._counts = Counter()
        self._auth_failures = 0

    def record(self, kind):
        with self._lock:
            self._counts[kind] += 1

    def auth_failure(self):
        with self._lock:
            self._auth_failures += 1

    def snapshot(self):
        with self._lock:
            return dict(self._counts), self._auth_failures


class _OriginHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _send(self, status, body, content_type, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)
        self.close_connection = True

    def do_GET(self):
        if self.headers.get("Authorization", "") != FIXTURE_ORIGIN_AUTH:
            self.server.auth_failure()
            self._send(403, b"forbidden", "text/plain; charset=utf-8")
            return
        path = urlsplit(self.path).path
        if path.startswith("/api/v1/videos/"):
            remote = path.removeprefix("/api/v1/videos/")
            stream = self.server.streams.get(remote)
            if stream is None:
                self._send(404, b"missing", "text/plain; charset=utf-8")
                return
            self.server.record("metadata")
            prefix = "/static/streaming-playlists/hls/" + ("private/" if stream["private"] else "") + remote + "/"
            metadata = {
                "isLive": True,
                "privacy": {"id": 3},
                "state": {"id": 1},
                "streamingPlaylists": [{"type": 1, "playlistUrl": self.server.origin + prefix + "0.m3u8"}],
            }
            self._send(200, json.dumps(metadata).encode("utf-8"), "application/json")
            return
        candidates = (
            ("/static/streaming-playlists/hls/private/", True),
            ("/static/streaming-playlists/hls/", False),
        )
        for prefix, expected_private in candidates:
            if not path.startswith(prefix):
                continue
            remainder = path.removeprefix(prefix)
            remote, separator, name = remainder.partition("/")
            stream = self.server.streams.get(remote)
            if (not separator or "/" in name or name in ("", ".", "..") or stream is None
                    or stream["private"] is not expected_private):
                break
            target = stream["directory"] / name
            if not target.is_file():
                break
            data = target.read_bytes()
            if name.endswith(".m3u8"):
                self.server.record("playlist")
                self._send(200, data, "application/vnd.apple.mpegurl")
                return
            if name.endswith(".ts"):
                self.server.record("segment")
                digest = hashlib.sha256(data).hexdigest()[:24]
                self._send(200, data, "video/mp2t", {
                    "ETag": f'"{digest}"',
                    "Cache-Control": "public, max-age=60, immutable",
                    "Accept-Ranges": "bytes",
                    "Content-Encoding": "identity",
                })
                return
            break
        self.server.record("missing")
        self._send(404, b"missing", "text/plain; charset=utf-8")


class _WatchAttributes(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.elements = {}

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        identifier = values.get("id")
        if identifier in ("eventLobby", "eventPlayer"):
            self.elements[identifier] = values


def _rss_bytes():
    try:
        import psutil
        return int(psutil.Process().memory_info().rss), "psutil"
    except Exception:
        pass
    if os.name == "nt":
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            psapi.GetProcessMemoryInfo.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(_ProcessMemoryCounters),
                ctypes.c_ulong,
            ]
            psapi.GetProcessMemoryInfo.restype = ctypes.c_int
            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            if psapi.GetProcessMemoryInfo(
                kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
            ):
                return int(counters.WorkingSetSize), "windows-working-set"
        except Exception:
            pass
    try:
        import resource
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(value if os.uname().sysname == "Darwin" else value * 1024), "resource-maxrss"
    except Exception:
        return None, "unavailable"


def _rss_monitor(stop, samples, interval=0.05):
    while not stop.wait(interval):
        current, _ = _rss_bytes()
        if current is not None:
            samples.append(current)


def _percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return ordered[index]


def _env_raw(name):
    raw = os.environ.get(name)
    return None if raw is None or not raw.strip() else raw.strip()


def _env_int_setting(name, default, *, minimum, maximum):
    raw = _env_raw(name)
    if raw is None:
        value, source = default, "default"
    else:
        try:
            value = int(raw)
        except ValueError as exc:
            raise pytest.UsageError(
                f"{name} must be an integer between {minimum} and {maximum}; got {raw!r}"
            ) from exc
        if not minimum <= value <= maximum:
            raise pytest.UsageError(
                f"{name} must be between {minimum} and {maximum}; got {value}"
            )
        source = "environment"
    return {"source": source, "requested": value, "effective": value}


def _env_float_setting(name, default, *, minimum, maximum=None):
    raw = _env_raw(name)
    if raw is None:
        value, source = float(default), "default"
    else:
        try:
            value = float(raw)
        except ValueError as exc:
            raise pytest.UsageError(f"{name} must be a finite number; got {raw!r}") from exc
        if not math.isfinite(value):
            raise pytest.UsageError(f"{name} must be a finite number; got {raw!r}")
        if value < minimum or (maximum is not None and value > maximum):
            bounds = f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
            raise pytest.UsageError(f"{name} must be {bounds}; got {value}")
        source = "environment"
    return {"source": source, "requested": value, "effective": value}


def _budget_configuration():
    generic_name = "CUEPORCH_LIVE_P95_MS"
    generic_raw = _env_raw(generic_name)
    generic_value = None
    if generic_raw is not None:
        try:
            generic_value = float(generic_raw)
        except ValueError as exc:
            raise pytest.UsageError(
                f"{generic_name} must be a positive finite number; got {generic_raw!r}"
            ) from exc
        if not math.isfinite(generic_value) or generic_value <= 0:
            raise pytest.UsageError(
                f"{generic_name} must be a positive finite number; got {generic_raw!r}"
            )
    settings, budgets = {}, {}
    for operation, default in P95_BUDGETS_MS.items():
        specific_name = f"CUEPORCH_LIVE_P95_{operation.upper()}_MS"
        specific_raw = _env_raw(specific_name)
        specific_value = None
        if specific_raw is not None:
            try:
                specific_value = float(specific_raw)
            except ValueError as exc:
                raise pytest.UsageError(
                    f"{specific_name} must be a positive finite number; got {specific_raw!r}"
                ) from exc
            if not math.isfinite(specific_value) or specific_value <= 0:
                raise pytest.UsageError(
                    f"{specific_name} must be a positive finite number; got {specific_raw!r}"
                )
        if specific_value is not None:
            value, source, env_name = specific_value, "environment", specific_name
        elif generic_value is not None:
            value, source, env_name = generic_value, "environment", generic_name
        else:
            value, source, env_name = float(default), "default", None
        settings[operation] = {
            "source": source, "env": env_name, "requested": value, "effective": value,
        }
        budgets[operation] = value
    return settings, budgets


@contextmanager
def _frozen_event_analytics_clock(frozen):
    original = event_analytics.time

    class _FrozenClock:
        @staticmethod
        def time():
            return frozen

    event_analytics.time = _FrozenClock
    try:
        yield
    finally:
        event_analytics.time = original


def _ffmpeg_executable():
    try:
        import imageio_ffmpeg
        executable = imageio_ffmpeg.get_ffmpeg_exe()
        if executable:
            return executable
    except Exception:
        pass
    executable = shutil.which("ffmpeg")
    if not executable:
        pytest.fail("FFmpeg is required to build the live-event stress streams.")
    return executable


def _generate_stream(ffmpeg, directory, width):
    directory.mkdir(parents=True, exist_ok=True)
    base = [
        ffmpeg, "-y", "-nostdin", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size={width}x180:rate=10", "-t", "4",
    ]
    tail = [
        "-g", "10", "-threads", "1", "-an", "-f", "hls",
        "-hls_time", "1", "-hls_playlist_type", "vod",
        "-hls_segment_filename", str(directory / "0-%d.ts"), str(directory / "0.m3u8"),
    ]
    attempts = (
        ("libx264", base + ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                            "-sc_threshold", "0"] + tail),
        ("mpeg4", base + ["-c:v", "mpeg4", "-q:v", "5", "-pix_fmt", "yuv420p"] + tail),
    )
    errors = []
    for codec, command in attempts:
        for previous in directory.iterdir():
            previous.unlink()
        completed = subprocess.run(
            command, capture_output=True, timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        playlist = directory / "0.m3u8"
        segments = sorted(directory.glob("0-*.ts"))
        if completed.returncode == 0 and playlist.is_file() and segments:
            return {
                "codec": codec,
                "segments": len(segments),
                "bytes": sum(path.stat().st_size for path in segments),
            }
        errors.append(f"{codec}: {completed.stderr.decode(errors='replace')[:240]}")
    raise AssertionError(f"FFmpeg could not generate {directory.name}: {' | '.join(errors)}")


def _timed_call(metrics, operation, method, url, *, expected, client=requests, timeout=30, **kwargs):
    started = perf_counter()
    response = client.request(method, url, timeout=timeout, **kwargs)
    metrics.record(operation, perf_counter() - started, response.status_code)
    allowed = (expected,) if isinstance(expected, int) else tuple(expected)
    if response.status_code not in allowed:
        raise AssertionError(
            f"{operation}: {method} {url} returned {response.status_code} "
            f"(expected {allowed}): {response.text[:300]}"
        )
    return response


def _watch_attributes(html):
    parser = _WatchAttributes()
    parser.feed(html)
    return parser.elements


def _absolute(base, address):
    if address.startswith(("http://", "https://")):
        return address
    return base + (address if address.startswith("/") else "/" + address)


def _first_segment(playlist):
    for line in playlist.splitlines():
        value = line.strip()
        if value and not value.startswith("#"):
            return value
    return None


def _receipt_path(tmp_path):
    configured = os.environ.get("CUEPORCH_LIVE_STRESS_RECEIPT", "").strip()
    return Path(configured).expanduser() if configured else tmp_path / "live-event-stress-receipt.json"


def _create_event(base, operator, slug, title, start, end):
    response = requests.post(base + "/api/live-events", headers=operator, json={
        "slug": slug,
        "title": title,
        "visibility": "public",
        "type": "live",
        "latency": "standard",
        "save_replay": False,
        "schedule": {"timezone": "UTC", "repeat": "none", "start": start, "end": end},
    }, timeout=30)
    if response.status_code != 201:
        raise AssertionError(f"Event creation returned {response.status_code}: {response.text[:300]}")
    saved = response.json()
    if saved.get("publication") != "eligible" or not saved.get("occurrences"):
        raise AssertionError(f"Event creation did not produce an eligible occurrence: {saved}")
    occurrence = saved["occurrences"][0]
    return {"id": saved["id"], "opens": occurrence["id"], "slug": slug, "title": title}


def _provision_occurrence(db, event, origin, remote):
    with closing(sqlite3.connect(db, timeout=30)) as con:
        con.execute("PRAGMA busy_timeout=30000")
        con.execute(
            "INSERT OR REPLACE INTO live_occurrence(event,opens,origin,remote,delivery) VALUES(?,?,?,?,?)",
            (event["id"], event["opens"], origin, remote, "ready"),
        )
        con.commit()


def _configure_registration(base, operator, uid):
    current = requests.get(f"{base}/api/live-events/{uid}/registration", headers=operator, timeout=30)
    if current.status_code != 200:
        raise AssertionError(f"Registration settings returned {current.status_code}: {current.text[:300]}")
    form = current.json()
    settings = dict(form["settings"])
    settings.update(enabled=True, first_name="required", last_name="off", attendance_analytics=True)
    updated = requests.put(f"{base}/api/live-events/{uid}/registration", headers=operator, json={
        "revision": form["revision"],
        "settings": settings,
    }, timeout=30)
    if updated.status_code != 200:
        raise AssertionError(f"Registration update returned {updated.status_code}: {updated.text[:300]}")
    saved = updated.json()
    if not saved["settings"]["enabled"] or not saved["settings"]["attendance_analytics"]:
        raise AssertionError(f"Registration settings were not stored: {saved}")
    return saved


def _caption_feeder(label, opens, token, input_url, barrier, metrics, results, errors):
    accepted = 0
    expected = []
    try:
        barrier.wait(timeout=20)
        with requests.Session() as session:
            for batch_index in range(CAPTION_BATCHES):
                lines = ["WEBVTT", ""]
                batch = []
                for offset_index in range(CAPTION_CUES_PER_BATCH):
                    index = batch_index * CAPTION_CUES_PER_BATCH + offset_index
                    start_ms = 500 + index * 600
                    end_ms = start_ms + 400
                    text = f"{label} live caption {index + 1:03d}"
                    lines.extend([
                        f"{formatted(start_ms)} --> {formatted(end_ms)}",
                        text,
                        "",
                    ])
                    batch.append({
                        "starts": opens * 1000 + start_ms,
                        "ends": opens * 1000 + end_ms,
                        "text": text,
                    })
                payload = ("\n".join(lines) + "\n").encode("utf-8")
                response = _timed_call(
                    metrics, "caption_post", "POST", input_url, expected=200, client=session,
                    data=payload,
                    headers={"Authorization": "Bearer " + token, "Content-Type": "text/vtt"},
                    timeout=30,
                )
                body = response.json()
                if body.get("accepted") != CAPTION_CUES_PER_BATCH or body.get("approval") != "eligible":
                    raise AssertionError(f"Caption batch was not fully accepted: {body}")
                accepted += body["accepted"]
                expected.extend(batch)
                if batch_index + 1 < CAPTION_BATCHES:
                    time.sleep(0.06)
    except Exception as exc:
        errors.append(f"caption feeder {label}: {type(exc).__name__}: {exc}")
    finally:
        results[label] = {"accepted": accepted, "expected": expected}


def _hls_reader(label, playlist_url, barrier, stop, metrics, errors):
    try:
        barrier.wait(timeout=20)
        with requests.Session() as session:
            for _ in range(80):
                if stop.is_set():
                    return
                playlist = _timed_call(
                    metrics, "stream_hls", "GET", playlist_url, expected=200,
                    client=session, timeout=30,
                )
                segment = _first_segment(playlist.text)
                if segment is None:
                    raise AssertionError(f"{label} playlist contained no segment")
                payload = _timed_call(
                    metrics, "stream_hls", "GET", urljoin(playlist_url, segment), expected=200,
                    client=session, timeout=30,
                )
                if not payload.content or payload.content[0] != 0x47:
                    raise AssertionError(f"{label} segment was not MPEG-TS")
                if stop.wait(0.025):
                    return
    except Exception as exc:
        errors.append(f"HLS reader {label}: {type(exc).__name__}: {exc}")


def _attendee_workflow(entry, base, slug, opens, metrics):
    link = entry["join"]
    if "#" not in link:
        raise AssertionError(f"Registration response lacked a join token: {link}")
    join_path, token = link.split("#", 1)
    with requests.Session() as session:
        joined = _timed_call(
            metrics, "attendee_join", "POST", _absolute(base, join_path), expected=200,
            client=session, json={"token": token}, timeout=30,
        )
        watch_url = _absolute(base, joined.json()["watch"])
        watch = _timed_call(metrics, "watch_get", "GET", watch_url, expected=200, client=session, timeout=30)
        first = _watch_attributes(watch.text)
        grant = first.get("eventLobby", {}).get("data-viewer-grant", "")
        address = first.get("eventPlayer", {}).get("data-address", "")
        if not grant or not address:
            raise AssertionError(f"Joined watch page lacked grant/address for {entry['email']}")
        shared = _timed_call(
            metrics, "share_post", "POST", watch_url, expected=200, client=session,
            data={"viewer_grant": grant, "share_joined_watch": "yes"}, timeout=30,
        )
        shared_attrs = _watch_attributes(shared.text)
        new_grant = shared_attrs.get("eventLobby", {}).get("data-viewer-grant", "")
        analytics_token = shared_attrs.get("eventPlayer", {}).get("data-analytics", "")
        address = _absolute(base, shared_attrs.get("eventPlayer", {}).get("data-address", ""))
        if not new_grant or new_grant == grant or not analytics_token or not address.endswith("0.m3u8"):
            raise AssertionError(f"Sharing did not issue a playback token for {entry['email']}")
        engagement_url = f"{base}/events/{slug}/{opens}/engagement"
        state_response = _timed_call(
            metrics, "qa_session", "GET", engagement_url, expected=200, client=session,
            headers={"X-CuePorch-Event-Viewer": new_grant}, timeout=30,
        )
        state = state_response.json()
        engagement_session = state.get("session", "")
        if not state.get("active") or not engagement_session:
            raise AssertionError(f"Q&A session was unavailable for {entry['email']}: {state}")
        _timed_call(
            metrics, "qa_post", "POST", engagement_url, expected=200, client=session,
            headers={
                "X-CuePorch-Event-Viewer": new_grant,
                "X-CuePorch-Engagement-Session": engagement_session,
            },
            json={
                "feature": "qa",
                "type": "question",
                "question": f"Synthetic question from {entry['email']}",
                "name": entry["first_name"],
                "anonymous": False,
            },
            timeout=30,
        )
        playlist = _timed_call(metrics, "attendee_hls", "GET", address, expected=200, client=session, timeout=30)
        segment = _first_segment(playlist.text)
        if segment is None:
            raise AssertionError(f"Protected playlist lacked a segment for {entry['email']}")
        payload = _timed_call(
            metrics, "attendee_hls", "GET", urljoin(address, segment), expected=200,
            client=session, timeout=30,
        )
        if len(payload.content) <= 188 or payload.content[0] != 0x47:
            raise AssertionError(f"Protected segment was not MPEG-TS for {entry['email']}")
        return {
            "id": entry["id"],
            "email": entry["email"],
            "first_name": entry["first_name"],
            "playback_token": analytics_token,
            "hls_playlist": playlist.status_code,
            "hls_segment": payload.status_code,
        }


def _speaker_negotiate(guest, base, operator, uid, opens, offer, answer, metrics):
    guest_url = f"{base}/api/guest-speaker/{guest['id']}"
    speaker_url = f"{base}/api/live-events/{uid}/{opens}/speakers/{guest['id']}"
    joined = _timed_call(
        metrics, "guest_join", "POST", guest_url, expected=201,
        headers={"Authorization": "Bearer " + guest["invite"]}, timeout=30,
    )
    session = joined.json()["session"]
    _timed_call(
        metrics, "speaker_admit", "PUT", speaker_url, expected=204, headers=operator,
        json={"admit": True}, timeout=30,
    )
    offer_response = _timed_call(
        metrics, "guest_offer", "PUT", guest_url, expected=200,
        headers={"Authorization": "Bearer " + session}, json={"offer": offer}, timeout=30,
    )
    revision = offer_response.json()["revision"]
    host_offer = _timed_call(
        metrics, "host_signal", "GET", speaker_url, expected=200, headers=operator, timeout=30,
    ).json()
    if host_offer.get("revision") != revision or host_offer.get("offer") != offer:
        raise AssertionError(f"Host did not observe the guest offer for {guest['name']}")
    _timed_call(
        metrics, "host_signal", "PUT", speaker_url, expected=204, headers=operator,
        json={"revision": revision, "answer": answer}, timeout=30,
    )
    guest_state = _timed_call(
        metrics, "guest_state", "GET", guest_url, expected=200,
        headers={"Authorization": "Bearer " + session}, timeout=30,
    ).json()
    if (not guest_state.get("admitted") or guest_state.get("on_air")
            or guest_state.get("answer") != answer or guest_state.get("revision") != revision):
        raise AssertionError(f"Guest did not receive the host answer: {guest_state}")
    return {"id": guest["id"], "name": guest["name"], "session": session, "revision": revision}


def _scene(identifier, layout, title):
    return {
        "id": identifier,
        "layout": layout,
        "background": "gradient" if layout == "title" else "solid",
        "color": "#244b4d" if layout == "title" else "#203235",
        "title": title,
        "subtitle": "Synthetic scale studio",
        "headline": "Live from CuePorch",
        "credit": "Stress suite",
        "image": None,
        "clip": None,
        "presentation": None,
    }


def _timing_summary(metrics, budgets):
    timings, statuses = metrics.snapshot()
    summary = {}
    failures = []
    for operation in P95_BUDGETS_MS:
        values = timings.get(operation, [])
        budget = budgets[operation]
        if not values:
            summary[operation] = {
                "count": 0, "statistic": "none", "p50_ms": None, "p95_ms": None,
                "max_ms": None, "aggregate_ms": None,
                "budget_ms": budget, "pass": False,
            }
            failures.append(f"{operation} produced no timing samples")
            continue
        p50 = round(_percentile(values, 0.5), 2)
        maximum = round(max(values), 2)
        if len(values) >= 20:
            statistic = "p95"
            aggregate = round(_percentile(values, 0.95), 2)
        else:
            statistic = "max"
            aggregate = maximum
        passed = aggregate <= budget
        summary[operation] = {
            "count": len(values), "statistic": statistic, "p50_ms": p50,
            "p95_ms": aggregate if statistic == "p95" else None,
            "max_ms": maximum, "aggregate_ms": aggregate,
            "budget_ms": budget, "pass": passed,
        }
        if not passed:
            failures.append(
                f"{operation} {statistic} {aggregate:.2f} ms exceeded budget {budget:.2f} ms"
            )
    return summary, statuses, failures


def test_live_event_stress_suite(tmp_path, monkeypatch):
    started = perf_counter()
    receipt_path = _receipt_path(tmp_path)
    workers_setting = _env_int_setting(
        "CUEPORCH_LIVE_WORKERS", DEFAULT_WORKERS, minimum=2, maximum=48
    )
    rss_setting = _env_float_setting(
        "CUEPORCH_LIVE_RSS_DELTA_MB", DEFAULT_RSS_DELTA_MB, minimum=1.0
    )
    budget_settings, budgets = _budget_configuration()
    workers = workers_setting["effective"]
    rss_limit_mb = rss_setting["effective"]
    rss_limit = int(rss_limit_mb * 1024 * 1024)
    budget_basis = (
        "Local baseline on this Windows worktree with real Werkzeug, SQLite, local FFmpeg HLS and 24 "
        "concurrent drivers: attendee-write p95 up to ~4.6 s and protected HLS p95 ~1.6 s, reads under "
        "0.6 s; budgets allow CI headroom (5-15 s) and can be overridden with "
        "CUEPORCH_LIVE_P95_<OPERATION>_MS or CUEPORCH_LIVE_P95_MS. Operations with fewer than 20 "
        "samples are evaluated and reported by max instead of p95."
    )
    receipt = {
        "schema": "cueporch.live-event-stress-suite.v1",
        "partial_checklist_evidence": ["15.04", "15.05", "15.08"],
        "full_checklist_signoff": False,
        "counts": {"streams": 3, "registration": REGISTRANT_COUNT, "guest_speakers": GUEST_COUNT},
        "budget_basis": budget_basis,
        "inputs": {
            "workers": workers_setting,
            "rss_delta_mb": rss_setting,
            "p95_ms": budget_settings,
            "budget_env": "CUEPORCH_LIVE_P95_<OPERATION>_MS or CUEPORCH_LIVE_P95_MS",
        },
        "thresholds": {
            "p95_ms": budgets,
            "rss_delta_mb": rss_limit_mb,
            "rss_limit_bytes": rss_limit,
            "workers": workers,
        },
    }
    metrics = _Metrics()
    log_collector = _LogCollector()
    baseline_threads = set(threading.enumerate())
    baseline_rss, rss_source = _rss_bytes()
    rss_samples = [baseline_rss] if baseline_rss is not None else []
    rss_stop = threading.Event()
    rss_thread = None
    if baseline_rss is not None:
        rss_thread = threading.Thread(
            target=_rss_monitor, args=(rss_stop, rss_samples), name="live-stress-rss", daemon=True
        )
        rss_thread.start()
    hls_stop = threading.Event()
    stream_root = tmp_path / "streams"
    background_threads = []
    background_errors = []
    cleanup_errors = []
    app = None
    server = None
    server_context = None
    origin_server = None
    origin_thread = None
    root_logger = None
    previous_root_level = None
    stop_callbacks = []
    error = None
    try:
        monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
        monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
        monkeypatch.setattr(
            "institution.library_caption_jobs.start", lambda *args, **kwargs: (lambda: None)
        )
        monkeypatch.setattr(event_captions.LiveCaptionJobs, "scan", lambda self: None)
        monkeypatch.setattr(event_replay_captions.ReplayCaptionJobs, "scan", lambda self: None)
        monkeypatch.setattr(event_peer, "authorization", lambda expected: FIXTURE_ORIGIN_AUTH)

        collection = tmp_path / "collection"
        (collection / "objects").mkdir(parents=True)
        (collection / "manifest.json").write_text(
            json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf-8"
        )
        db = tmp_path / "workspace.sqlite"
        operator_token = secrets.token_urlsafe(32)
        operator = {"Authorization": "Bearer " + operator_token}
        app = create_app(collection, db, operator_token, "station")
        root_logger = logging.getLogger()
        previous_root_level = root_logger.level
        root_logger.addHandler(log_collector)
        root_logger.setLevel(logging.DEBUG)
        stop_callbacks = [
            (name, stop) for name, stop in app.extensions.items()
            if name.startswith("stop_") and callable(stop)
        ]
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        server_context = service_worker(server)
        server_context.__enter__()
        base = f"http://127.0.0.1:{server.server_port}"

        ffmpeg = _ffmpeg_executable()
        stream_specs = [
            {"remote": "stress-stream-a", "width": 320, "private": True},
            {"remote": "stress-stream-b", "width": 352, "private": True},
            {"remote": "stress-stream-c", "width": 384, "private": True},
        ]
        for spec in stream_specs:
            spec["directory"] = stream_root / spec["remote"]
        generation_started = perf_counter()
        with ThreadPoolExecutor(max_workers=len(stream_specs)) as pool:
            generated = list(pool.map(
                lambda spec: _generate_stream(ffmpeg, spec["directory"], spec["width"]), stream_specs
            ))
        receipt["streams"] = {
            "count": len(stream_specs),
            "generated_by_ffmpeg": True,
            "generation_s": round(perf_counter() - generation_started, 3),
            "details": {
                spec["remote"]: result for spec, result in zip(stream_specs, generated)
            },
        }
        origin_streams = {
            spec["remote"]: {"directory": spec["directory"], "private": spec["private"]}
            for spec in stream_specs
        }
        origin_server = _OriginServer(origin_streams)
        origin_thread = threading.Thread(
            target=origin_server.serve_forever, name="live-stress-origin", daemon=True
        )
        origin_thread.start()
        origin = origin_server.origin

        now = datetime.now(timezone.utc)
        start = (now - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M")
        end = (now + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M")
        stream_a = _create_event(base, operator, "stress-captions-a", "Stress captions A", start, end)
        stream_b = _create_event(base, operator, "stress-captions-b", "Stress captions B", start, end)
        registration = _create_event(base, operator, "stress-registration", "Stress registration", start, end)
        studio = _create_event(base, operator, "stress-studio", "Stress studio room", start, end)

        _configure_registration(base, operator, registration["id"])
        _timed_call(
            metrics, "event_setup", "PUT",
            f"{base}/api/live-events/{registration['id']}/{registration['opens']}/engagement",
            expected=200, headers=operator,
            json={"feature": "qa", "enabled": True, "anonymous": True, "review": False},
            timeout=30,
        )
        _provision_occurrence(db, stream_a, origin, "stress-stream-a")
        _provision_occurrence(db, stream_b, origin, "stress-stream-b")
        _provision_occurrence(db, registration, origin, "stress-stream-c")
        _provision_occurrence(db, studio, origin, "stress-stream-a")
        receipt["events"] = {
            "stream_a": stream_a,
            "stream_b": stream_b,
            "registration": registration,
            "studio": studio,
        }

        feeder_info = {}
        hls_targets = {}
        for label, event in (("stream-a", stream_a), ("stream-b", stream_b)):
            contributor = _timed_call(
                metrics, "event_setup", "POST",
                f"{base}/api/live-events/{event['id']}/{event['opens']}/caption-contributor",
                expected=201, headers=operator, json={"language": "en"}, timeout=30,
            ).json()
            if not contributor.get("active") or contributor.get("language") != "en" or not contributor.get("token"):
                raise AssertionError(f"Caption contributor was not issued for {label}: {contributor}")
            input_url = _absolute(base, contributor["endpoint"])
            watch_response = _timed_call(
                metrics, "watch_get", "GET",
                f"{base}/events/{event['slug']}?occurrence={event['opens']}",
                expected=200, timeout=30,
            )
            attrs = _watch_attributes(watch_response.text)
            address = attrs.get("eventPlayer", {}).get("data-address", "")
            if not address:
                raise AssertionError(f"Caption stream watch page had no media address for {label}")
            feeder_info[label] = {
                "uid": event["id"], "opens": event["opens"], "slug": event["slug"],
                "token": contributor["token"], "input_url": input_url,
            }
            hls_targets[label] = _absolute(base, address)

        caption_results = {}
        barrier = threading.Barrier(1 + len(feeder_info) + len(hls_targets))
        feeder_threads = []
        hls_threads = []
        for label, info in feeder_info.items():
            thread = threading.Thread(
                target=_caption_feeder,
                args=(label, info["opens"], info["token"], info["input_url"], barrier, metrics,
                      caption_results, background_errors),
                name=f"caption-feeder-{label}", daemon=True,
            )
            feeder_threads.append(thread)
            background_threads.append(thread)
        for label, address in hls_targets.items():
            thread = threading.Thread(
                target=_hls_reader,
                args=(label, address, barrier, hls_stop, metrics, background_errors),
                name=f"hls-reader-{label}", daemon=True,
            )
            hls_threads.append(thread)
            background_threads.append(thread)
        for thread in background_threads:
            thread.start()
        barrier.wait(timeout=20)

        attendee_inputs = [
            {
                "email": f"scale-attendee-{index:03d}@example.test",
                "first_name": "=1+1" if index == 0 else f"Attendee {index:03d}",
            }
            for index in range(REGISTRANT_COUNT)
        ]
        registration_url = f"{base}/api/live-events/{registration['id']}/{registration['opens']}/registrants"

        def register_attendee(item):
            response = _timed_call(
                metrics, "registration_post", "POST", registration_url, expected=201,
                headers=operator, json=item, timeout=30,
            )
            data = response.json()
            if not isinstance(data.get("id"), str) or "#" not in str(data.get("join", "")):
                raise AssertionError(f"Registration did not return a join link: {data}")
            return data["id"], data["join"]

        with ThreadPoolExecutor(max_workers=workers) as pool:
            registered = list(pool.map(register_attendee, attendee_inputs))
        entries = [
            item | {"id": registration_id, "join": join_link}
            for item, (registration_id, join_link) in zip(attendee_inputs, registered)
        ]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            attendee_results = list(pool.map(
                lambda entry: _attendee_workflow(
                    entry, base, registration["slug"], registration["opens"], metrics
                ),
                entries,
            ))
        if len(attendee_results) != REGISTRANT_COUNT:
            raise AssertionError(f"Only {len(attendee_results)} attendees completed the workflow")

        for thread in feeder_threads:
            thread.join(timeout=30)
        if any(thread.is_alive() for thread in feeder_threads):
            raise AssertionError("Caption feeder threads did not finish")
        hls_stop.set()
        for thread in hls_threads:
            thread.join(timeout=30)
        if any(thread.is_alive() for thread in hls_threads):
            raise AssertionError("HLS reader threads did not finish")
        if background_errors:
            raise AssertionError("; ".join(background_errors))

        caption_receipt = {}
        for label, info in feeder_info.items():
            result = caption_results.get(label, {"accepted": 0, "expected": []})
            expected = result["expected"]
            with closing(sqlite3.connect(db, timeout=30)) as con:
                con.execute("PRAGMA busy_timeout=30000")
                stored = [
                    {"starts": row[0], "ends": row[1], "text": row[2]}
                    for row in con.execute(
                        "SELECT starts,ends,text FROM live_caption_cue WHERE event=? AND opens=? ORDER BY starts",
                        (info["uid"], info["opens"]),
                    )
                ]
            viewer = _timed_call(
                metrics, "caption_viewer", "GET",
                f"{base}/events/{info['slug']}/{info['opens']}/captions",
                expected=200, timeout=30,
            ).json()
            endpoint_cues = viewer.get("cues", [])
            dropped = max(0, result["accepted"] - len(stored))
            matches = stored == expected and endpoint_cues == expected
            caption_receipt[label] = {
                "event": info["uid"],
                "occurrence": info["opens"],
                "expected": len(expected),
                "accepted": result["accepted"],
                "stored": len(stored),
                "endpoint_cues": len(endpoint_cues),
                "dropped": dropped,
                "all_cues_match": matches,
                "enabled": viewer.get("enabled"),
                "language": viewer.get("language"),
                "source": viewer.get("source"),
            }
            if (result["accepted"] != len(expected) or dropped != 0 or not matches
                    or not viewer.get("enabled") or viewer.get("language") != "en"
                    or viewer.get("source") != "external"):
                raise AssertionError(f"Caption integrity failed for {label}: {caption_receipt[label]}")
        receipt["captions"] = caption_receipt

        expected_emails = {item["email"] for item in attendee_inputs}
        csv_response = _timed_call(
            metrics, "csv_export", "GET",
            f"{base}/api/live-events/{registration['id']}/{registration['opens']}/registration/export",
            expected=200, headers=operator, timeout=30,
        )
        csv_rows = list(csv.DictReader(io.StringIO(csv_response.text)))
        expected_names = {
            item["email"]: ("'=1+1" if item["first_name"] == "=1+1" else item["first_name"])
            for item in attendee_inputs
        }
        csv_emails = [row["email"] for row in csv_rows]
        csv_checks = {
            "rows": len(csv_rows),
            "unique_emails": len(set(csv_emails)),
            "all_emails_exact": set(csv_emails) == expected_emails,
            "all_occurrences": all(row["occurrence"] == str(registration["opens"]) for row in csv_rows),
            "all_api_sources": all(row["registration_source"] == "api" for row in csv_rows),
            "sentinel_escaped": all(
                row["first_name"] == expected_names[row["email"]] for row in csv_rows
            ),
            "sentinel_raw_safe": "'=1+1" in csv_response.text,
        }
        if not all((
            csv_checks["rows"] == REGISTRANT_COUNT,
            csv_checks["unique_emails"] == REGISTRANT_COUNT,
            csv_checks["all_emails_exact"],
            csv_checks["all_occurrences"],
            csv_checks["all_api_sources"],
            csv_checks["sentinel_escaped"],
            csv_checks["sentinel_raw_safe"],
        )):
            raise AssertionError(f"Registrant CSV integrity failed: {csv_checks}")

        roster_rows = []
        page_sizes = []
        totals = []
        offsets = []
        for offset in (0, 50, 100):
            page = _timed_call(
                metrics, "roster_get", "GET",
                f"{base}/api/live-events/{registration['id']}/{registration['opens']}/registrants?offset={offset}",
                expected=200, headers=operator, timeout=30,
            ).json()
            totals.append(page.get("total"))
            page_sizes.append(len(page.get("attendees", [])))
            offsets.append(page.get("offset"))
            roster_rows.extend(page.get("attendees", []))
        roster_emails = [row["email"] for row in roster_rows]
        roster_ids = [row["id"] for row in roster_rows]
        roster_sentinel = [
            row["answers"].get("first_name") for row in roster_rows
            if row["email"] == "scale-attendee-000@example.test"
        ]
        roster_checks = {
            "pages": 3,
            "totals": totals,
            "page_sizes": page_sizes,
            "offsets": offsets,
            "rows": len(roster_rows),
            "unique_ids": len(set(roster_ids)),
            "unique_emails": len(set(roster_emails)),
            "all_emails_exact": set(roster_emails) == expected_emails,
            "sentinel_raw": roster_sentinel == ["=1+1"],
        }
        if not all((
            totals == [REGISTRANT_COUNT] * 3,
            page_sizes == [50, 50, 20],
            offsets == [0, 50, 100],
            len(roster_rows) == REGISTRANT_COUNT,
            len(set(roster_ids)) == REGISTRANT_COUNT,
            len(set(roster_emails)) == REGISTRANT_COUNT,
            roster_checks["all_emails_exact"],
            roster_checks["sentinel_raw"],
        )):
            raise AssertionError(f"Registrant roster integrity failed: {roster_checks}")

        playback_tokens = [row["playback_token"] for row in attendee_results]
        if len(playback_tokens) != REGISTRANT_COUNT or any(not token for token in playback_tokens):
            raise AssertionError("Attendee workflows did not all return a playback token")
        playback_now = time.time()
        with _frozen_event_analytics_clock(playback_now):
            playback_barrier = threading.Barrier(workers)
            playback_batches = [playback_tokens[index::workers] for index in range(workers)]

            def post_playback(batch):
                playback_barrier.wait(timeout=30)
                posted = 0
                for token in batch:
                    _timed_call(
                        metrics, "playback_post", "POST", base + "/api/event-playback",
                        expected=204, headers={"X-CuePorch-Playback": token},
                        json={
                            "sequence": 1, "watched": 1000, "played": True,
                            "playing": True, "completed": False,
                        },
                        timeout=30,
                    )
                    posted += 1
                return posted

            with ThreadPoolExecutor(max_workers=workers) as pool:
                playback_samples = sum(pool.map(post_playback, playback_batches))
            if playback_samples != REGISTRANT_COUNT:
                raise AssertionError(f"Only {playback_samples} playback samples were posted")
            analytics_response = _timed_call(
                metrics, "analytics_get", "GET",
                f"{base}/api/live-events/{registration['id']}/{registration['opens']}/analytics",
                expected=200, headers=operator, timeout=30,
            ).json()
            live_metrics = analytics_response["live"]
            if not (
                live_metrics["loads"] == REGISTRANT_COUNT
                and live_metrics["plays"] == REGISTRANT_COUNT
                and live_metrics["watched_seconds"] == REGISTRANT_COUNT
                and live_metrics["peak"] == REGISTRANT_COUNT
                and live_metrics["current"] == REGISTRANT_COUNT
                and live_metrics["average_seconds_per_load"] == 1.0
            ):
                raise AssertionError(f"Analytics integrity failed: {live_metrics}")

        attendance_response = _timed_call(
            metrics, "attendance_get", "GET",
            f"{base}/api/live-events/{registration['id']}/{registration['opens']}/attendance",
            expected=200, headers=operator, timeout=30,
        ).json()
        attendance = attendance_response["attendance"]
        if not (
            attendance["registered"] == REGISTRANT_COUNT
            and attendance["measured_live"] == REGISTRANT_COUNT
            and attendance["unmeasured_live"] == 0
            and attendance["confirmed_live"] == REGISTRANT_COUNT
            and attendance["live_attendance_fraction"] == 1.0
            and attendance["measured_live_attendance_fraction"] == 1.0
        ):
            raise AssertionError(f"Attendance integrity failed: {attendance}")

        qa_overview = _timed_call(
            metrics, "qa_overview", "GET",
            f"{base}/api/live-events/{registration['id']}/{registration['opens']}/engagement",
            expected=200, headers=operator, timeout=30,
        ).json()["qa"]
        if (not qa_overview["policy"]["enabled"]
                or len(qa_overview["questions"]) != REGISTRANT_COUNT
                or any(question["state"] != "published" for question in qa_overview["questions"])):
            raise AssertionError(f"Q&A integrity failed: {qa_overview['policy']}")

        isolation_receipt = {}
        for label, other in (("stream_a", stream_a), ("studio", studio)):
            other_base = f"{base}/api/live-events/{other['id']}/{other['opens']}"
            other_csv = _timed_call(
                metrics, "isolation_get", "GET", other_base + "/registration/export",
                expected=200, headers=operator, timeout=30,
            )
            other_rows = list(csv.DictReader(io.StringIO(other_csv.text)))
            other_roster = _timed_call(
                metrics, "isolation_get", "GET", other_base + "/registrants?offset=0",
                expected=200, headers=operator, timeout=30,
            ).json()
            other_attendance = _timed_call(
                metrics, "isolation_get", "GET", other_base + "/attendance",
                expected=200, headers=operator, timeout=30,
            ).json()["attendance"]
            other_analytics = _timed_call(
                metrics, "isolation_get", "GET", other_base + "/analytics",
                expected=200, headers=operator, timeout=30,
            ).json()
            other_qa = _timed_call(
                metrics, "isolation_get", "GET", other_base + "/engagement",
                expected=200, headers=operator, timeout=30,
            ).json()["qa"]
            roster_attendance = other_roster.get("attendance") or {}
            phase_metrics = {
                phase: other_analytics.get(phase) or {} for phase in ("live", "replay")
            }
            checks = {
                "csv_rows": len(other_rows),
                "roster_total": other_roster.get("total"),
                "roster_attendees": len(other_roster.get("attendees", [])),
                "roster_attendance": roster_attendance,
                "attendance": other_attendance,
                "analytics": phase_metrics,
                "qa_questions": len(other_qa.get("questions", [])),
            }
            isolation_receipt[label] = checks
            zero_attendance = all(
                other_attendance.get(key) == 0
                for key in ("registered", "measured_live", "confirmed_live", "unmeasured_live")
            ) and all(
                roster_attendance.get(key) == 0
                for key in ("registered", "measured_live", "confirmed_live")
            )
            zero_analytics = all(
                phase_metrics[phase].get(key) == 0
                for phase in ("live", "replay")
                for key in ("loads", "plays", "peak", "current")
            )
            if not (
                checks["csv_rows"] == 0
                and checks["roster_total"] == 0
                and checks["roster_attendees"] == 0
                and zero_attendance
                and zero_analytics
                and checks["qa_questions"] == 0
            ):
                raise AssertionError(f"Cross-event isolation failed for {label}: {checks}")

        wrong_opens = registration["opens"] + 3600
        wrong_open_statuses = {}
        for suffix in (
            "registrants?offset=0", "registration/export", "attendance", "analytics", "engagement",
        ):
            probe = _timed_call(
                metrics, "isolation_probe", "GET",
                f"{base}/api/live-events/{registration['id']}/{wrong_opens}/{suffix}",
                expected=404, headers=operator, timeout=30,
            )
            wrong_open_statuses[suffix] = probe.status_code

        with closing(sqlite3.connect(db, timeout=30)) as con:
            con.execute("PRAGMA busy_timeout=30000")
            db_counts = {
                "registrants": con.execute(
                    "SELECT count(*) FROM live_event_registrant WHERE event=? AND opens=?",
                    (registration["id"], registration["opens"]),
                ).fetchone()[0],
                "viewer_registrants": con.execute(
                    "SELECT count(*) FROM viewer_registrant WHERE kind='event' AND subject=?",
                    (registration["id"],),
                ).fetchone()[0],
                "sharing": con.execute(
                    """SELECT count(*) FROM live_attendee_sharing s
                       JOIN live_event_registrant r ON r.id=s.registrant
                       WHERE r.event=? AND r.opens=? AND s.revoked=0""",
                    (registration["id"], registration["opens"]),
                ).fetchone()[0],
                "sessions": con.execute(
                    """SELECT count(*) FROM live_attendee_session s
                       JOIN live_attendee_sharing h ON h.id=s.sharing
                       JOIN live_event_registrant r ON r.id=h.registrant
                       WHERE r.event=? AND r.opens=?""",
                    (registration["id"], registration["opens"]),
                ).fetchone()[0],
                "playback": con.execute(
                    "SELECT count(*) FROM live_playback WHERE event=? AND opens=? AND phase='live' AND played=1",
                    (registration["id"], registration["opens"]),
                ).fetchone()[0],
                "questions": con.execute(
                    "SELECT count(*) FROM live_question WHERE event=? AND opens=?",
                    (registration["id"], registration["opens"]),
                ).fetchone()[0],
            }
        if any(count != REGISTRANT_COUNT for count in db_counts.values()):
            raise AssertionError(f"Database attendee integrity failed: {db_counts}")
        receipt["registrants"] = {
            "expected": REGISTRANT_COUNT,
            "registered": len(registered),
            "joined": len(attendee_results),
            "watch_sessions": len(attendee_results),
            "playback_samples": playback_samples,
            "hls_playlists": sum(row["hls_playlist"] == 200 for row in attendee_results),
            "hls_segments": sum(row["hls_segment"] == 200 for row in attendee_results),
            "qa_questions": len(qa_overview["questions"]),
            "csv": csv_checks,
            "roster": roster_checks,
            "attendance": attendance,
            "analytics_live": live_metrics,
            "database": db_counts,
            "other_event_isolation": isolation_receipt,
            "wrong_opens": {"occurrence": wrong_opens, "statuses": wrong_open_statuses},
        }

        speakers_url = f"{base}/api/live-events/{studio['id']}/{studio['opens']}/speakers"
        _timed_call(
            metrics, "event_setup", "PUT", speakers_url, expected=204, headers=operator,
            json={"review": True}, timeout=30,
        )

        def invite_guest(index):
            name = f"Guest Speaker {index + 1:02d}"
            response = _timed_call(
                metrics, "speaker_invite", "POST", speakers_url, expected=201,
                headers=operator, json={"name": name}, timeout=30,
            )
            saved = response.json()
            link = saved.get("link", "")
            if "#" not in link:
                raise AssertionError(f"Speaker invitation lacked a link token: {saved}")
            return {"id": saved["id"], "name": name, "invite": link.split("#", 1)[1], "link": link}

        with ThreadPoolExecutor(max_workers=GUEST_COUNT) as pool:
            guests = list(pool.map(invite_guest, range(GUEST_COUNT)))
        if len(guests) != GUEST_COUNT or len({guest["id"] for guest in guests}) != GUEST_COUNT:
            raise AssertionError("Seven distinct guest invitations were not created")
        capacity = _timed_call(
            metrics, "speaker_invite", "POST", speakers_url, expected=409,
            headers=operator, json={"name": "Guest Speaker 08"}, timeout=30,
        )
        if "seven" not in capacity.text.lower():
            raise AssertionError(f"Capacity rejection was not specific: {capacity.text[:300]}")

        offer = (
            "v=0\r\no=- 100 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n"
            "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
        )
        answer = (
            "v=0\r\no=- 200 1 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n"
            "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
        )
        with ThreadPoolExecutor(max_workers=GUEST_COUNT) as pool:
            negotiated = list(pool.map(
                lambda guest: _speaker_negotiate(
                    guest, base, operator, studio["id"], studio["opens"], offer, answer, metrics
                ),
                guests,
            ))
        sessions = {item["id"]: item["session"] for item in negotiated}
        initial_speakers = _timed_call(
            metrics, "stage_switch", "GET", speakers_url, expected=200, headers=operator, timeout=30,
        ).json()["speakers"]
        if (len(initial_speakers) != GUEST_COUNT
                or not all(row["admitted"] and row["joined"] and not row["on_air"]
                           for row in initial_speakers)):
            raise AssertionError(f"Initial speaker roster was incomplete: {initial_speakers}")
        active_sequence = []
        for index, guest in enumerate(guests):
            if index:
                _timed_call(
                    metrics, "stage_switch", "PUT", f"{speakers_url}/{guests[index - 1]['id']}",
                    expected=204, headers=operator, json={"on_air": False}, timeout=30,
                )
            _timed_call(
                metrics, "stage_switch", "PUT", f"{speakers_url}/{guest['id']}",
                expected=204, headers=operator, json={"on_air": True}, timeout=30,
            )
            roster = _timed_call(
                metrics, "stage_switch", "GET", speakers_url, expected=200, headers=operator, timeout=30,
            ).json()["speakers"]
            active = [row["id"] for row in roster if row["on_air"]]
            if active != [guest["id"]]:
                raise AssertionError(f"Stage switch did not isolate {guest['id']}: {active}")
            active_sequence.append(active[0])
        if active_sequence != [guest["id"] for guest in guests]:
            raise AssertionError("Stage switch sequence did not visit every guest")
        last_id, first_id = guests[-1]["id"], guests[0]["id"]
        last_state = _timed_call(
            metrics, "guest_state", "GET", f"{base}/api/guest-speaker/{last_id}", expected=200,
            headers={"Authorization": "Bearer " + sessions[last_id]}, timeout=30,
        ).json()
        first_state = _timed_call(
            metrics, "guest_state", "GET", f"{base}/api/guest-speaker/{first_id}", expected=200,
            headers={"Authorization": "Bearer " + sessions[first_id]}, timeout=30,
        ).json()
        if not last_state.get("on_air") or first_state.get("on_air"):
            raise AssertionError("Guest stage state did not match the host roster")

        scenes_url = f"{base}/api/live-events/{studio['id']}/{studio['opens']}/scenes"
        initial_scenes = _timed_call(
            metrics, "scene_get", "GET", scenes_url, expected=200, headers=operator, timeout=30,
        ).json()
        brand = dict(initial_scenes["brand"])
        ident_one, ident_two = secrets.token_hex(16), secrets.token_hex(16)
        title_scene = _scene(ident_one, "title", "Opening slate")
        grid_scene = _scene(ident_two, "grid", "Seven guest grid")
        saved_one = _timed_call(
            metrics, "scene_save", "PUT", scenes_url, expected=200, headers=operator,
            json={"revision": initial_scenes["revision"], "brand": brand,
                  "scenes": [title_scene, grid_scene]},
            timeout=30,
        ).json()
        revision_one = saved_one.get("revision")
        if (not revision_one or revision_one == initial_scenes["revision"]
                or [scene["id"] for scene in saved_one["scenes"]] != [ident_one, ident_two]):
            raise AssertionError(f"Initial scene deck save failed: {saved_one}")
        stale = _timed_call(
            metrics, "scene_save", "PUT", scenes_url, expected=409, headers=operator,
            json={"revision": initial_scenes["revision"], "brand": brand,
                  "scenes": [grid_scene, title_scene]},
            timeout=30,
        )
        saved_two = _timed_call(
            metrics, "scene_save", "PUT", scenes_url, expected=200, headers=operator,
            json={"revision": revision_one, "brand": brand,
                  "scenes": list(reversed(saved_one["scenes"]))},
            timeout=30,
        ).json()
        revision_two = saved_two.get("revision")
        if (not revision_two or revision_two == revision_one
                or [scene["id"] for scene in saved_two["scenes"]] != [ident_two, ident_one]):
            raise AssertionError(f"Scene deck transition failed: {saved_two}")
        persisted_scenes = _timed_call(
            metrics, "scene_get", "GET", scenes_url, expected=200, headers=operator, timeout=30,
        ).json()
        if (persisted_scenes.get("revision") != revision_two
                or [scene["id"] for scene in persisted_scenes["scenes"]] != [ident_two, ident_one]):
            raise AssertionError("Scene deck order did not persist")
        studio_html = _timed_call(
            metrics, "studio_page", "GET",
            f"{base}/operator/live-events/{studio['id']}/{studio['opens']}/studio",
            expected=200, headers=operator, timeout=30,
        ).text
        if "data-scene-endpoint" not in studio_html or "data-speaker-endpoint" not in studio_html:
            raise AssertionError("Studio room page did not expose scene and speaker endpoints")
        receipt["speakers"] = {
            "host": "operator",
            "expected_guests": GUEST_COUNT,
            "invited": len(guests),
            "joined": len(negotiated),
            "admitted": sum(row["admitted"] for row in initial_speakers),
            "signaled_offer_answer": len(negotiated),
            "capacity_8th_status": capacity.status_code,
            "capacity_message": capacity.text[:200],
            "stage_switch_sequence": active_sequence,
            "final_on_air": last_id,
        }
        receipt["scenes"] = {
            "event": studio["id"],
            "occurrence": studio["opens"],
            "initial_revision": initial_scenes["revision"],
            "saved_revisions": [revision_one, revision_two],
            "stale_conflict_status": stale.status_code,
            "initial_order": [ident_one, ident_two],
            "final_order": [ident_two, ident_one],
            "template_count": len(initial_scenes.get("templates", [])),
            "studio_page_status": 200,
        }
    except BaseException as exc:
        error = exc
        receipt["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        hls_stop.set()
        for thread in background_threads:
            if thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=10)
        if origin_server is not None:
            with suppress(Exception):
                origin_server.shutdown()
            with suppress(Exception):
                origin_server.server_close()
        if origin_thread is not None:
            origin_thread.join(timeout=5)
        if server_context is not None:
            with suppress(Exception):
                server_context.__exit__(None, None, None)
        for name, callback in reversed(stop_callbacks):
            try:
                callback()
            except Exception as exc:
                cleanup_errors.append(f"{name}: {type(exc).__name__}: {exc}")
        if root_logger is not None:
            with suppress(Exception):
                root_logger.removeHandler(log_collector)
            with suppress(Exception):
                root_logger.setLevel(previous_root_level)
        if stream_root.exists():
            try:
                shutil.rmtree(stream_root)
            except Exception as exc:
                cleanup_errors.append(f"remove streams: {type(exc).__name__}: {exc}")
        if rss_thread is not None:
            rss_stop.set()
            rss_thread.join(timeout=5)
        peak_rss = max(rss_samples) if rss_samples else None
        deadline = time.monotonic() + 5
        while True:
            after_threads = list(threading.enumerate())
            extra_threads = [
                thread for thread in after_threads
                if thread not in baseline_threads and thread.is_alive()
            ]
            if not extra_threads or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        after_count = len(after_threads)
        after_rss, _ = _rss_bytes()
        rss_delta = after_rss - baseline_rss if baseline_rss is not None and after_rss is not None else None
        rss_peak_delta = peak_rss - baseline_rss if baseline_rss is not None and peak_rss is not None else None
        background_joined = all(not thread.is_alive() for thread in background_threads)
        origin_stopped = origin_server is None or (origin_thread is not None and not origin_thread.is_alive())
        rss_sampler_stopped = rss_thread is None or not rss_thread.is_alive()
        stream_removed = not stream_root.exists()
        cueporch_threads = [thread.name for thread in extra_threads if thread.name.startswith("CuePorch")]
        if origin_server is not None:
            origin_counts, origin_auth_failures = origin_server.snapshot()
        else:
            origin_counts, origin_auth_failures = {}, 0
        teardown_checks = {
            "baseline_thread_count": len(baseline_threads),
            "after_thread_count": after_count,
            "thread_count_delta": after_count - len(baseline_threads),
            "extra_threads": [thread.name for thread in extra_threads],
            "cueporch_threads": cueporch_threads,
            "background_threads_joined": background_joined,
            "origin_stopped": origin_stopped,
            "rss_sampler_stopped": rss_sampler_stopped,
            "rss_samples": len(rss_samples),
            "rss_sampler": "50ms background monitor" if rss_thread is not None else "baseline-only",
            "stream_dirs_removed": stream_removed,
            "rss_source": rss_source,
            "rss_baseline_bytes": baseline_rss,
            "rss_peak_bytes": peak_rss,
            "rss_after_bytes": after_rss,
            "rss_delta_bytes": rss_delta,
            "rss_peak_delta_bytes": rss_peak_delta,
            "rss_limit_bytes": rss_limit,
            "cleanup_errors": cleanup_errors,
        }
        receipt["teardown"] = teardown_checks
        if "streams" in receipt:
            receipt["streams"]["origin_requests"] = origin_counts
            receipt["streams"]["origin_auth_failures"] = origin_auth_failures
        timings, statuses, failures = _timing_summary(metrics, budgets)
        failures = list(failures) + list(cleanup_errors)
        http_500 = sum(count for code, count in statuses.items() if code >= 500)
        if http_500:
            failures.append(f"HTTP 5xx responses: {http_500}")
        lock_errors = log_collector.lock_errors()
        if lock_errors:
            failures.append(f"SQLite lock errors logged: {len(lock_errors)}")
        if not background_joined:
            failures.append("background worker threads were still alive after cleanup")
        if not origin_stopped:
            failures.append("local FFmpeg origin server thread did not stop")
        if not rss_sampler_stopped:
            failures.append("RSS monitor thread did not stop")
        if not stream_removed:
            failures.append(f"stream temp directory was not removed: {stream_root}")
        if origin_auth_failures:
            failures.append(f"local origin rejected {origin_auth_failures} authorization headers")
        if origin_counts.get("metadata", 0) < 3 or origin_counts.get("playlist", 0) < 3 or origin_counts.get("segment", 0) < 3:
            failures.append(f"local FFmpeg origin was not exercised for all streams: {origin_counts}")
        if extra_threads:
            failures.append(
                "threads leaked after teardown: "
                + ", ".join(sorted(thread.name for thread in extra_threads))
            )
        if rss_delta is not None and rss_delta > rss_limit:
            failures.append(f"RSS grew by {rss_delta} bytes (limit {rss_limit})")
        if rss_peak_delta is not None and rss_peak_delta > rss_limit:
            failures.append(f"peak RSS grew by {rss_peak_delta} bytes (limit {rss_limit})")
        receipt["timings"] = timings
        receipt["http_status_counts"] = {str(code): count for code, count in sorted(statuses.items())}
        receipt["http_500"] = http_500
        receipt["sqlite_lock_errors"] = lock_errors
        receipt["failures"] = failures
        receipt["duration_s"] = round(perf_counter() - started, 3)
        receipt["pass"] = error is None and not failures
        receipt["receipt_path"] = str(receipt_path)
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert receipt["pass"], f"Live-event stress suite failed: {receipt.get('failures')}"


def test_live_environment_validation_records_requested_values(monkeypatch):
    monkeypatch.delenv("CUEPORCH_LIVE_P95_MS", raising=False)
    for operation in P95_BUDGETS_MS:
        monkeypatch.delenv(f"CUEPORCH_LIVE_P95_{operation.upper()}_MS", raising=False)
    monkeypatch.setenv("CUEPORCH_LIVE_WORKERS", "12")
    assert _env_int_setting(
        "CUEPORCH_LIVE_WORKERS", DEFAULT_WORKERS, minimum=2, maximum=48
    ) == {"source": "environment", "requested": 12, "effective": 12}
    monkeypatch.setenv("CUEPORCH_LIVE_WORKERS", "100")
    with pytest.raises(pytest.UsageError, match="CUEPORCH_LIVE_WORKERS"):
        _env_int_setting("CUEPORCH_LIVE_WORKERS", DEFAULT_WORKERS, minimum=2, maximum=48)
    monkeypatch.setenv("CUEPORCH_LIVE_RSS_DELTA_MB", "0")
    with pytest.raises(pytest.UsageError, match="CUEPORCH_LIVE_RSS_DELTA_MB"):
        _env_float_setting("CUEPORCH_LIVE_RSS_DELTA_MB", DEFAULT_RSS_DELTA_MB, minimum=1.0)
    monkeypatch.setenv("CUEPORCH_LIVE_RSS_DELTA_MB", "128.5")
    assert _env_float_setting(
        "CUEPORCH_LIVE_RSS_DELTA_MB", DEFAULT_RSS_DELTA_MB, minimum=1.0
    ) == {"source": "environment", "requested": 128.5, "effective": 128.5}
    monkeypatch.setenv("CUEPORCH_LIVE_P95_MS", "not-a-number")
    with pytest.raises(pytest.UsageError, match="CUEPORCH_LIVE_P95_MS"):
        _budget_configuration()
    monkeypatch.setenv("CUEPORCH_LIVE_P95_MS", "1000")
    settings, budgets = _budget_configuration()
    assert set(budgets) == set(P95_BUDGETS_MS)
    assert all(value == 1000 for value in budgets.values())
    assert all(entry["requested"] == 1000 and entry["effective"] == 1000
               for entry in settings.values())


def test_live_log_collector_captures_exception_tracebacks():
    collector = _LogCollector()
    root_logger = logging.getLogger()
    previous_level = root_logger.level
    root_logger.addHandler(collector)
    root_logger.setLevel(logging.DEBUG)
    try:
        try:
            raise RuntimeError("database is locked")
        except RuntimeError:
            logging.getLogger("media_bandwidth").exception("Could not record media bandwidth")
            logging.getLogger("library_analytics").exception("Could not record download analytics")
    finally:
        root_logger.removeHandler(collector)
        root_logger.setLevel(previous_level)
    captured = "\n".join(collector.messages)
    assert "Could not record media bandwidth" in captured
    assert "Could not record download analytics" in captured
    assert "Traceback (most recent call last)" in captured
    assert "RuntimeError: database is locked" in captured
    assert collector.lock_errors()
    assert collector not in root_logger.handlers
    assert root_logger.level == previous_level


def test_live_frozen_event_analytics_clock_prevents_window_drop():
    frozen = time.time() - event_analytics.WINDOW - 60
    with closing(sqlite3.connect(":memory:")) as con:
        con.row_factory = sqlite3.Row
        con.executescript(event_analytics.SCHEMA)
        con.execute(
            "CREATE TABLE video_analytics_viewer(session TEXT PRIMARY KEY, viewer TEXT NOT NULL)"
        )
        with _frozen_event_analytics_clock(frozen):
            for index in range(2):
                assert event_analytics.record(
                    con, "event", 1000, "live", f"session-{index}",
                    {"sequence": 1, "watched": 1000, "played": True, "playing": True, "completed": False},
                )
            assert event_analytics.time.time() == frozen
            inside = event_analytics.summarize(con, "event", 1000, "live")["live"]
        assert event_analytics.time is time
        after = event_analytics.summarize(con, "event", 1000, "live")["live"]
    assert (inside["loads"], inside["plays"], inside["peak"], inside["current"]) == (2, 2, 2, 2)
    assert after["loads"] == 2 and after["plays"] == 2 and after["peak"] == 2
    assert after["current"] == 0
