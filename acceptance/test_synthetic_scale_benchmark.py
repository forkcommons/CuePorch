"""Synthetic large-library benchmark through the real CuePorch server.

Covers checklist row 15.09. The receipt records p50/p95 timings, configured
budgets, integrity checks and RSS growth. Override budgets with
CUEPORCH_SCALE_P95_<OPERATION>_MS or CUEPORCH_SCALE_P95_MS, select the receipt
path with CUEPORCH_SCALE_RECEIPT, and cap record count with
CUEPORCH_SCALE_RECORDS (maximum 5,000).
"""

import ctypes
import hashlib
import json
import logging
import math
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import pytest
import requests
from werkzeug.serving import make_server

from cueporch import verify, work_id
from export_institution import export as export_collection
from institution import create_app
from test_drive_import import QuietHandler, service_worker


INSTITUTION = "station"
DEFAULT_RECORDS = 2_500
MAX_RECORDS = 5_000
DEFAULT_WORKERS = 12
PAGE_SIZE = 100


P95_BUDGETS_MS = {
    "library_page": 4_000,
    "search_filter": 4_000,
    "bulk_visibility": 8_000,
    "bulk_delete": 8_000,
    "folder_move": 8_000,
    "catalog_html": 8_000,
    "watch_html": 5_000,
    "export": 15_000,
}


class _LogCollector(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []
        self.lock = threading.Lock()

    def emit(self, record):
        with self.lock:
            self.messages.append(record.getMessage())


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


def _percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, math.ceil(fraction * len(ordered)) - 1)
    return ordered[index]


def _budget_ms(operation):
    specific = os.environ.get(f"CUEPORCH_SCALE_P95_{operation.upper()}_MS")
    generic = os.environ.get("CUEPORCH_SCALE_P95_MS")
    raw = specific if specific is not None else generic
    return float(raw) if raw not in (None, "") else float(P95_BUDGETS_MS[operation])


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
        pytest.fail("FFmpeg is required to build the synthetic scale fixture.")
    return executable


def _make_fixture_object(root, scratch):
    clip = scratch / "scale-fixture.mp4"
    executable = _ffmpeg_executable()
    command = [
        executable,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=64x64:rate=5",
        "-t",
        "1",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-an",
        str(clip),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=30)
    except subprocess.CalledProcessError:
        fallback = command[: command.index("libx264") - 1] + ["mpeg4", "-q:v", "12"] + command[command.index("-movflags"):]
        subprocess.run(fallback, check=True, capture_output=True, timeout=30)
    data = clip.read_bytes()
    assert data.startswith(b"\x00\x00\x00") or b"ftyp" in data[:64]
    digest = hashlib.sha256(data).hexdigest()
    objects = root / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    (objects / digest).write_bytes(data)
    clip.unlink()
    return digest, len(data)


def _manifest_work(index, digest, size):
    source_id = f"scale-{index:05d}"
    title_prefix = "Archive" if index % 2 == 0 else "Field reel"
    public_source = index % 3 != 2
    return {
        "id": work_id(INSTITUTION, "cueporch-upload", source_id),
        "source_id": source_id,
        "title": f"{title_prefix} {index:05d}",
        "provider": "cueporch-upload",
        "disposition": "ready",
        "source_url": f"https://media.example.test/scale/{index:05d}.mp4",
        "source_privacy": "public" if public_source else "private",
        "source_embed_policy": "anywhere",
        "duration_seconds": 60 + (index % 540),
        "source_creator": f"Creator {index % 25:02d}",
        "source_tags": ["scale", f"bucket-{index % 7}", "even" if index % 2 == 0 else "odd"],
        "library_added_at": f"2026-01-{(index % 28) + 1:02d}T00:00:00+00:00",
        "files": [
            {
                "role": "playback",
                "format": "mp4",
                "sha256": digest,
                "bytes": size,
                "name": "scale-fixture.mp4",
            }
        ],
    }


def _seed_database(db, works, folders):
    alpha, beta, destination = folders
    privacy_rows = []
    placement_rows = []
    for index, work in enumerate(works):
        uid = work["id"]
        if index % 3 == 0:
            settings = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
            share_key = None
        elif index % 3 == 1:
            settings = {"visibility": "unlisted", "embed": "disabled", "domains": [], "download": False}
            share_key = f"share-{index:05d}"
        else:
            settings = {"visibility": "private", "embed": "disabled", "domains": [], "download": False}
            share_key = None
        revision = hashlib.sha256(f"revision-{index}".encode()).hexdigest()[:32]
        privacy_rows.append((uid, json.dumps(settings), None, revision, share_key))
        if index % 3 == 0:
            placement_rows.append((uid, alpha))
        elif index % 3 == 1:
            placement_rows.append((uid, beta))
    with closing(sqlite3.connect(db, timeout=30)) as con, con:
        con.execute("PRAGMA busy_timeout=30000")
        con.executemany(
            "INSERT INTO library_folder(id,parent,name,color) VALUES(?,?,?,?)",
            [
                (alpha, None, "Scale Alpha", "#135462"),
                (beta, None, "Scale Beta", "#794522"),
                (destination, None, "Scale Destination", "#38628f"),
            ],
        )
        con.executemany(
            "INSERT INTO library_privacy(work,settings,password_hash,revision,share_key) VALUES(?,?,?,?,?)",
            privacy_rows,
        )
        con.executemany("INSERT INTO library_placement(work,folder) VALUES(?,?)", placement_rows)


def _receipt_file(tmp_path):
    configured = os.environ.get("CUEPORCH_SCALE_RECEIPT", "").strip()
    path = Path(configured).expanduser() if configured else tmp_path / "synthetic-scale-benchmark-receipt.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def test_synthetic_scale_benchmark(tmp_path, monkeypatch):
    raw_count = os.environ.get("CUEPORCH_SCALE_RECORDS", str(DEFAULT_RECORDS))
    records = max(50, min(MAX_RECORDS, int(raw_count)))
    workers = max(2, min(32, int(os.environ.get("CUEPORCH_SCALE_WORKERS", str(DEFAULT_WORKERS)))))
    rss_delta_limit = int(float(os.environ.get("CUEPORCH_SCALE_RSS_DELTA_MB", "256")) * 1024 * 1024)
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    monkeypatch.setattr("institution.library_caption_jobs.start", lambda *args, **kwargs: (lambda: None))
    monkeypatch.setattr("institution.account_notices.start", lambda *args, **kwargs: (lambda: None))
    monkeypatch.setattr("institution.event_series_translation.start", lambda *args, **kwargs: (lambda: None))
    monkeypatch.setattr("institution.review_push.start", lambda *args, **kwargs: None)

    root = tmp_path / "scale-collection"
    db = tmp_path / "scale.sqlite"
    digest, object_size = _make_fixture_object(root, tmp_path)
    works = [_manifest_work(index, digest, object_size) for index in range(records)]
    manifest_path = root / "manifest.json"
    manifest_path.write_text(
        json.dumps({"institution": INSTITUTION, "schema": 1, "works": works}, separators=(",", ":")),
        encoding="utf-8",
    )
    manifest_digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    operator = "scale-benchmark-operator-credential-0123456789"
    folders = (uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex)
    alpha, beta, destination = folders
    moved_indices = [index for index in range(records) if index % 6 == 0][:100]
    deleted_indices = [index for index in range(records) if index % 6 == 2][:50]
    visibility_indices = [index for index in range(records) if index % 6 == 3][:100]
    moved_ids = [works[index]["id"] for index in moved_indices]
    deleted_ids = [works[index]["id"] for index in deleted_indices]
    visibility_ids = [works[index]["id"] for index in visibility_indices]
    moved_set, deleted_set, visibility_set = set(moved_ids), set(deleted_ids), set(visibility_ids)
    moved_indexes, deleted_indexes, visibility_indexes = (
        set(moved_indices),
        set(deleted_indices),
        set(visibility_indices),
    )
    public_watch_indices = [
        index
        for index in range(records)
        if index % 3 == 0
        and index not in moved_indexes
        and index not in deleted_indexes
        and index not in visibility_indexes
    ]
    watch_indices = public_watch_indices[:12]
    budgets = {operation: _budget_ms(operation) for operation in P95_BUDGETS_MS}
    receipt_path = _receipt_file(tmp_path)
    started = time.perf_counter()
    receipt = {
        "schema": "cueporch.synthetic-scale-benchmark.v1",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "records": records,
        "workers": workers,
        "fixture": {"sha256": digest, "bytes": object_size, "objects_expected": 1},
        "operations": {},
        "budgets_ms": budgets,
        "budget_basis": (
            "Local baseline on this Windows worktree: concurrent reads and bulk mutations p95 <= 1.0 s "
            "and full export ~0.3 s at 2,500 records; budgets 4-15 s allow CI headroom and can be "
            "overridden with CUEPORCH_SCALE_P95_<OPERATION>_MS or CUEPORCH_SCALE_P95_MS."
        ),
        "rss": {"delta_limit_bytes": rss_delta_limit},
        "checks": {},
        "failures": [],
        "pass": False,
    }
    failures = receipt["failures"]
    timings = {operation: [] for operation in P95_BUDGETS_MS}
    timings_lock = threading.Lock()
    task_lock = threading.Lock()
    lock_errors = []
    http_500s = []
    http_errors = []
    export_result = {"count": None, "target": str(tmp_path / "scale-export")}
    collector = _LogCollector()

    def record_failure(message):
        with task_lock:
            failures.append(message)

    def add_timing(operation, elapsed):
        with timings_lock:
            timings[operation].append(elapsed)

    def http_call(base, label, method, path, payload=None, expected=(200,)):
        started_call = time.perf_counter()
        try:
            with requests.Session() as session:
                response = session.request(
                    method,
                    base + path,
                    headers={"Authorization": "Bearer " + operator},
                    json=payload,
                    timeout=45,
                )
            elapsed = time.perf_counter() - started_call
            add_timing(label, elapsed)
            if response.status_code >= 500:
                with task_lock:
                    http_500s.append(f"{method} {path} -> {response.status_code}")
            if response.status_code not in expected:
                record_failure(f"{label}: {method} {path} returned {response.status_code}: {response.text[:300]}")
                return response
            lowered = response.text.lower()
            if any(marker in lowered for marker in ("sqlite_busy", "database is locked", "database table is locked")):
                with task_lock:
                    lock_errors.append(f"{method} {path}: {response.text[:300]}")
            if label in ("catalog_html", "watch_html"):
                if "<html" not in lowered:
                    record_failure(f"{label}: {path} did not return HTML")
            elif label in ("library_page", "search_filter"):
                body = response.json()
                if body.get("page_size") != PAGE_SIZE or len(body.get("items", [])) > PAGE_SIZE:
                    record_failure(f"{label}: invalid pagination envelope for {path}")
            elif label == "bulk_visibility":
                if response.json().get("updated") != len(payload["works"]):
                    record_failure(f"{label}: expected {len(payload['works'])} updated, got {response.text[:200]}")
            elif label == "bulk_delete":
                if response.json().get("queued") != len(payload["items"]):
                    record_failure(f"{label}: expected {len(payload['items'])} queued, got {response.text[:200]}")
            return response
        except Exception as error:
            add_timing(label, time.perf_counter() - started_call)
            with task_lock:
                http_errors.append(f"{label}: {method} {path}: {error!r}")
            return None

    def export_task(base, target):
        del base
        started_export = time.perf_counter()
        try:
            count = export_collection(root, db, target)
            export_result["count"] = count
        except Exception:
            record_failure("export: " + traceback.format_exc())
            count = None
        add_timing("export", time.perf_counter() - started_export)
        return count

    def build_tasks(base):
        tasks = []
        root_pages = max(1, (sum(1 for index in range(records) if index % 3 == 2) + PAGE_SIZE - 1) // PAGE_SIZE)
        folder_pages = max(1, (sum(1 for index in range(records) if index % 3 == 0) + PAGE_SIZE - 1) // PAGE_SIZE)
        for page in range(1, root_pages + 1):
            tasks.append(("library_page", "GET", f"/api/library/page?page={page}", None, (200,)))
        for page in range(1, folder_pages + 1):
            query = urlencode({"folder": alpha, "page": page, "sort": "title-desc"})
            tasks.append(("library_page", "GET", f"/api/library/page?{query}", None, (200,)))
        for page in range(1, max(2, (records // 2 + PAGE_SIZE - 1) // PAGE_SIZE) + 1):
            query = urlencode({"scope": "workspace", "q": "archive", "page": page})
            tasks.append(("search_filter", "GET", f"/api/library/page?{query}", None, (200,)))
        for query in [
            {"scope": "workspace", "q": "archive", "creator": "Creator 03"},
            {"scope": "workspace", "q": "field", "privacy": "public"},
            {"scope": "workspace", "q": "scale", "kind": "video"},
            {"scope": "workspace", "q": "archive", "sort": "long", "facets": "1"},
            {"folder": beta, "privacy": "unlisted", "page": 2},
            {"folder": alpha, "creator": "Creator 07", "page": 1},
        ]:
            query_string = urlencode(query)
            tasks.append(("search_filter", "GET", f"/api/library/page?{query_string}", None, (200,)))
        for start in range(0, len(visibility_ids), 50):
            chunk = visibility_ids[start : start + 50]
            tasks.append((
                "bulk_visibility",
                "PUT",
                "/api/library/privacy",
                {"works": chunk, "visibility": "unlisted", "embed": "disabled", "domains": [], "download": False},
                (200,),
            ))
        for start in range(0, len(deleted_ids), 25):
            chunk = deleted_ids[start : start + 25]
            tasks.append(("bulk_delete", "POST", "/api/library/recently-deleted", {"kind": "work", "items": chunk}, (202,)))
        for start in range(0, len(moved_ids), 20):
            chunk = moved_ids[start : start + 20]
            tasks.append(("folder_move", "PUT", "/api/library/placement", {"works": chunk, "folder": destination}, (204,)))
        for query in (
            {"q": "archive"},
            {"q": "field"},
            {"q": "scale"},
            {"q": "archive", "page": 2},
            {},
        ):
            path = "/watch" + ("?" + urlencode(query) if query else "")
            tasks.append(("catalog_html", "GET", path, None, (200,)))
        for index in watch_indices:
            uid = works[index]["id"]
            tasks.append(("watch_html", "GET", f"/watch/work/{uid}", None, (200,)))
        return tasks

    with ExitStack() as cleanup:
        app = create_app(root, db, operator, INSTITUTION)
        app.logger.addHandler(collector)
        app.logger.setLevel(logging.DEBUG)
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        _seed_database(db, works, folders)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"
        baseline_rss, rss_method = _rss_bytes()
        receipt["rss"].update({"baseline_bytes": baseline_rss, "method": rss_method})
        peak_rss = [baseline_rss or 0]
        monitor_stop = threading.Event()

        def monitor_memory():
            while not monitor_stop.wait(0.05):
                current, _ = _rss_bytes()
                if current and current > peak_rss[0]:
                    peak_rss[0] = current

        monitor = threading.Thread(target=monitor_memory, daemon=True)
        monitor.start()
        try:
            tasks = build_tasks(base)
            with ThreadPoolExecutor(max_workers=workers) as executor:
                futures = []
                for label, method, path, payload, expected in tasks:
                    futures.append(executor.submit(http_call, base, label, method, path, payload, expected))
                futures.insert(min(15, len(futures)), executor.submit(export_task, base, Path(export_result["target"])))
                for future in as_completed(futures):
                    future.result()
        except Exception:
            record_failure("load: " + traceback.format_exc())
        finally:
            monitor_stop.set()
            monitor.join(5)

        after_rss, _ = _rss_bytes()
        receipt["rss"].update(
            {
                "peak_bytes": peak_rss[0],
                "after_bytes": after_rss,
                "delta_bytes": max(0, peak_rss[0] - (baseline_rss or 0)),
            }
        )

        try:
            with closing(sqlite3.connect(db, timeout=30)) as con:
                con.row_factory = sqlite3.Row
                hidden = {
                    row[0]
                    for row in con.execute("SELECT item FROM library_deleted_item WHERE kind='work'")
                }
                placements = dict(con.execute("SELECT work,folder FROM library_placement"))
                privacy = {
                    row["work"]: json.loads(row["settings"])
                    for row in con.execute("SELECT work,settings FROM library_privacy")
                }
            expected_remaining = records - len(deleted_ids)
            expected_root = sum(
                1
                for index in range(records)
                if index % 3 == 2 and works[index]["id"] not in deleted_set
            )
            expected_alpha = sum(
                1
                for index in range(records)
                if index % 3 == 0
                and works[index]["id"] not in moved_set
                and works[index]["id"] not in deleted_set
            )
            expected_destination = sum(1 for uid in moved_ids if uid not in hidden)
            root_last_page_number = max(1, (expected_root + PAGE_SIZE - 1) // PAGE_SIZE)
            expected_root_last_items = expected_root - (root_last_page_number - 1) * PAGE_SIZE
            expected_archive = sum(
                1 for index in range(records)
                if index % 2 == 0 and works[index]["id"] not in deleted_set
            )
            expected_archive_creator = sum(
                1 for index in range(records)
                if index % 2 == 0 and index % 25 == 3 and works[index]["id"] not in deleted_set
            )
            with requests.Session() as session:
                headers = {"Authorization": "Bearer " + operator}
                page_one = session.get(base + "/api/library/page?page=1", headers=headers, timeout=30)
                root_page = session.get(
                    base + f"/api/library/page?page={root_last_page_number}", headers=headers, timeout=30
                )
                search_page = session.get(
                    base + "/api/library/page?scope=workspace&q=archive", headers=headers, timeout=30
                )
                creator_page = session.get(
                    base + "/api/library/page?scope=workspace&q=archive&creator=Creator+03",
                    headers=headers, timeout=30,
                )
                facet_page = session.get(
                    base + "/api/library/page?scope=workspace&q=archive&facets=1", headers=headers, timeout=30
                )
                alpha_page = session.get(base + f"/api/library/page?{urlencode({'folder': alpha, 'page': 1})}", headers=headers, timeout=30)
                destination_page = session.get(
                    base + f"/api/library/page?{urlencode({'folder': destination, 'page': 1})}", headers=headers, timeout=30
                )
                deleted_probe = session.get(
                    base + f"/api/library/page?{urlencode({'work': deleted_ids[0]})}", headers=headers, timeout=30
                )
                visibility_probe = session.get(
                    base + f"/api/library/page?{urlencode({'work': visibility_ids[0]})}", headers=headers, timeout=30
                )
            receipt["checks"].update(
                {
                    "root_total": root_page.status_code == 200 and root_page.json()["total"] == expected_root,
                    "root_last_page": (
                        page_one.status_code == 200
                        and root_page.status_code == 200
                        and root_page.json()["total"] == expected_root
                        and len(root_page.json()["items"]) == expected_root_last_items
                        and page_one.json()["total"] == expected_root
                    ),
                    "search_filter_results": (
                        search_page.status_code == 200
                        and search_page.json()["total"] == expected_archive
                        and all("archive" in item["title"].lower() for item in search_page.json()["items"])
                        and creator_page.status_code == 200
                        and creator_page.json()["total"] == expected_archive_creator
                        and all(item["creator"] == "Creator 03" for item in creator_page.json()["items"])
                    ),
                    "facets_present": (
                        facet_page.status_code == 200
                        and "Creator 03" in facet_page.json().get("creators", [])
                        and "unlisted" in facet_page.json().get("privacy_modes", [])
                    ),
                    "alpha_total": alpha_page.status_code == 200 and alpha_page.json()["total"] == expected_alpha,
                    "destination_total": destination_page.status_code == 200
                    and destination_page.json()["total"] == expected_destination,
                    "destination_placement": all(placements.get(uid) == destination for uid in moved_ids),
                    "deleted_hidden_db": hidden == deleted_set,
                    "deleted_probe_404": deleted_probe.status_code == 404,
                    "visibility_applied": all(privacy[uid]["visibility"] == "unlisted" for uid in visibility_ids),
                    "visibility_api": visibility_probe.status_code == 200
                    and visibility_probe.json().get("visibility") == "unlisted",
                    "remaining_manifest_verified": verify(root) == records,
                    "manifest_unchanged": hashlib.sha256(manifest_path.read_bytes()).hexdigest() == manifest_digest,
                    "single_object": len(list((root / "objects").iterdir())) == 1
                    and (root / "objects" / digest).is_file(),
                    "export_count": export_result["count"] == records,
                    "export_target": Path(export_result["target"]).is_dir()
                    and (Path(export_result["target"]) / "SHA256.json").is_file(),
                    "http_500_free": not http_500s,
                    "http_errors_free": not http_errors,
                    "sqlite_lock_free": not lock_errors,
                    "rss_bounded": baseline_rss is not None
                    and (peak_rss[0] - baseline_rss) <= rss_delta_limit,
                }
            )
            receipt["expected"] = {
                "remaining": expected_remaining,
                "root": expected_root,
                "alpha": expected_alpha,
                "destination": expected_destination,
            }
        except Exception:
            receipt["checks"]["integrity_completed"] = False
            record_failure("integrity: " + traceback.format_exc())

        log_messages = list(collector.messages)
        for message in log_messages:
            lowered = message.lower()
            if any(marker in lowered for marker in ("sqlite_busy", "database is locked", "database table is locked")):
                lock_errors.append(message[:300])
        receipt["checks"]["sqlite_lock_free"] = not lock_errors
        if http_500s:
            record_failure("HTTP 500 responses: " + "; ".join(http_500s[:5]))
        if http_errors:
            record_failure("HTTP request errors: " + "; ".join(http_errors[:5]))
        if lock_errors:
            record_failure("SQLite lock errors: " + "; ".join(str(item) for item in lock_errors[:5]))
        for name, passed in receipt["checks"].items():
            if not passed:
                record_failure(f"integrity check failed: {name}")
        app.logger.removeHandler(collector)

    operation_summary = {}
    for operation, values in timings.items():
        milliseconds = [value * 1000.0 for value in values]
        p50 = _percentile(milliseconds, 0.50)
        p95 = _percentile(milliseconds, 0.95)
        budget = budgets[operation]
        operation_summary[operation] = {
            "count": len(values),
            "min_ms": round(min(milliseconds), 3) if milliseconds else None,
            "p50_ms": round(p50, 3) if p50 is not None else None,
            "p95_ms": round(p95, 3) if p95 is not None else None,
            "max_ms": round(max(milliseconds), 3) if milliseconds else None,
            "budget_ms": budget,
            "within_budget": p95 is not None and p95 <= budget,
        }
        if p95 is None:
            record_failure(f"operation produced no timing samples: {operation}")
        elif p95 > budget:
            record_failure(f"p95 budget exceeded for {operation}: {p95:.1f}ms > {budget:.1f}ms")
    receipt["operations"] = operation_summary
    receipt["lock_error_samples"] = lock_errors[:5]
    receipt["http_500_samples"] = http_500s[:5]
    receipt["duration_seconds"] = round(time.perf_counter() - started, 3)
    receipt["pass"] = not failures
    receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    assert not failures, "\n".join(failures)
    assert receipt["pass"] is True
