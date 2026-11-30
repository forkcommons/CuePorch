"""Acceptance test: fresh 10k-work manifest exercised through the real Flask app."""

import hashlib
import json
import secrets
import time
from contextlib import ExitStack
from unittest.mock import patch

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import work_id
from institution import create_app
from test_drive_import import QuietHandler, service_worker

COUNT = 10_000
INSTITUTION = "station"


def _work(i):
    source_id = f"src-{i:05d}"
    return {
        "id": work_id(INSTITUTION, "upload", source_id),
        "source_id": source_id,
        "title": f"Reel {i:05d}",
        "provider": "upload",
        "disposition": "owner file needed",
        "source_url": f"https://media.example/works/{i:05d}.mp4",
        "source_privacy": "private",
        "duration_seconds": 60 + i,
        "files": [],
    }


def _write_manifest(root):
    works = [_work(i) for i in range(COUNT)]
    data = {"schema": 1, "institution": INSTITUTION, "works": works}
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    (root / "manifest.json").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def inventory(tmp_path):
    root = tmp_path / "collection"
    root.mkdir()
    (root / "objects").mkdir()
    digest = _write_manifest(root)
    db = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    with patch.dict("os.environ", {"CUEPORCH_PUBLIC_URL": ""}):
        with patch("institution.library_worker.start", return_value=lambda: None):
            with ExitStack() as cleanup:
                app = create_app(root, db, operator, INSTITUTION)
                for name, stop in app.extensions.items():
                    if name.startswith("stop_") and callable(stop):
                        cleanup.callback(stop)
                yield {
                    "client": app.test_client(),
                    "root": root,
                    "operator": operator,
                    "digest": digest,
                }


def test_large_library_inventory(inventory):
    client = inventory["client"]
    auth = {"Authorization": "Bearer " + inventory["operator"]}
    manifest_path = inventory["root"] / "manifest.json"

    assert client.get("/api/library").status_code == 403

    manifest = json.loads(manifest_path.read_bytes())
    expected_ids = [w["id"] for w in manifest["works"]]
    assert len(expected_ids) == COUNT == len(set(expected_ids))
    first_work, last_work = manifest["works"][0], manifest["works"][-1]

    cold_t0 = time.monotonic()
    cold = client.get("/api/library", headers=auth)
    cold_elapsed = time.monotonic() - cold_t0
    assert cold.status_code == 200, cold.status_code
    cold_items = cold.get_json()
    assert [item["id"] for item in cold_items] == expected_ids
    for idx, work in ((0, first_work), (-1, last_work)):
        item = cold_items[idx]
        assert item["id"] == work["id"]
        assert item["title"] == work["title"]
        assert item["duration_seconds"] == work["duration_seconds"]
        assert item["quality"] == work["disposition"]
        assert item["source"] == work["source_url"]
        assert item["watch_later"] is False
    assert hashlib.sha256(manifest_path.read_bytes()).hexdigest() == inventory["digest"]

    warm_t0 = time.monotonic()
    warm = client.get("/api/library", headers=auth)
    warm_elapsed = time.monotonic() - warm_t0
    assert warm.status_code == 200, warm.status_code
    warm_items = warm.get_json()
    assert [item["id"] for item in warm_items] == expected_ids
    for idx, work in ((0, first_work), (-1, last_work)):
        item = warm_items[idx]
        assert item["id"] == work["id"]
        assert item["title"] == work["title"]
        assert item["duration_seconds"] == work["duration_seconds"]
        assert item["watch_later"] is False
    assert hashlib.sha256(manifest_path.read_bytes()).hexdigest() == inventory["digest"]

    print(f"scanned ids: {len(expected_ids)}")
    print(f"digest: {inventory['digest']}")
    print(f"cold: {cold_elapsed:.4f}s, {len(cold.data)} bytes")
    print(f"warm: {warm_elapsed:.4f}s, {len(warm.data)} bytes")


def test_large_library_browser_rendering(inventory):
    app = inventory['client'].application
    operator = inventory['operator']
    server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
    with service_worker(server):
        base_url = f'http://127.0.0.1:{server.server_port}'
        with sync_playwright() as pw, chromium(pw) as browser:
            page = browser.new_page()
            page.goto(base_url + '/operator/library')
            page.fill('#key', operator)
            page.click('#load')

            rows = page.locator('#items tr')
            expect(rows).to_have_count(100)

            range_label = page.locator('#workRange')
            initial_range = range_label.inner_text()
            first_title = rows.first.locator('.work-title').inner_text()

            page.locator('#workNext').click()
            expect(rows.first.locator('.work-title')).not_to_have_text(first_title)
            expect(rows).to_have_count(100)
            page_two_title = rows.first.locator('.work-title').inner_text()

            page_two_checkbox = rows.first.locator('input[type=checkbox]')
            page_two_checkbox.check()
            expect(page_two_checkbox).to_be_checked()

            page.locator('#workPrev').click()
            expect(rows.first.locator('.work-title')).to_have_text(first_title)
            expect(rows).to_have_count(100)

            page.locator('#workNext').click()
            expect(rows.first.locator('.work-title')).to_have_text(page_two_title)
            expect(rows).to_have_count(100)
            expect(rows.first.locator('input[type=checkbox]')).to_be_checked()

            expected_last_title = _work(COUNT - 1)['title']
            search = page.locator('#search')
            search.fill(expected_last_title)
            expect(rows).to_have_count(1)
            expect(rows.first.locator('.work-title')).to_have_text(expected_last_title)

            search.fill('')
            expect(rows).to_have_count(100)
            expect(range_label).to_have_text(initial_range)

