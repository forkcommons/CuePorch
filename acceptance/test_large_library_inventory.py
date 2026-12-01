"""Acceptance test: fresh 10k-work manifest exercised through the real Flask app."""

import errno
import hashlib
import io
import json
import secrets
import shutil
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import verify, work_id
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


def _write_manifest(root, count):
    works = [_work(i) for i in range(count)]
    data = {"schema": 1, "institution": INSTITUTION, "works": works}
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    (root / "manifest.json").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def _inventory(tmp_path, count, *, local_worker=False):
    root = tmp_path / "collection"
    root.mkdir()
    (root / "objects").mkdir()
    digest = _write_manifest(root, count)
    db = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    with ExitStack() as cleanup:
        cleanup.enter_context(patch.dict("os.environ", {"CUEPORCH_PUBLIC_URL": "", "CUEPORCH_PEERTUBE_ORIGIN": ""}))
        if not local_worker:
            cleanup.enter_context(patch("institution.library_worker.start", return_value=lambda: None))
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


@pytest.fixture
def inventory(tmp_path):
    with _inventory(tmp_path, COUNT) as current:
        yield current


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


def test_archive_capacity_rehearsal(tmp_path, monkeypatch):
    count = 25_000
    limit = 8_192
    team_doc = b"Archive source transcript.\n" * 128
    digest = hashlib.sha256(team_doc).hexdigest()
    monkeypatch.setenv("CUEPORCH_MAX_UPLOAD_BYTES", str(limit))
    with _inventory(tmp_path, count, local_worker=True) as inventory:
        client, root = inventory["client"], inventory["root"]
        operator = inventory["operator"]
        auth = {"Authorization": "Bearer " + operator}

        def upload(name, data, identity=None):
            return client.post("/api/library/uploads", headers=auth, data={
                "file": (io.BytesIO(data), name + ".txt"), "upload_id": str(identity or uuid.uuid4()),
            })

        def get(path):
            result = client.get(path, headers=auth)
            assert result.status_code == 200
            return result.get_json()

        def storage():
            values = get("/api/library/storage")
            return values["archive_objects"], values["archive_object_bytes"]

        def wait_for_trash(predicate):
            until = time.monotonic() + 8
            while time.monotonic() < until:
                records = get(trash)
                if predicate(records):
                    return records
                time.sleep(0.05)
            pytest.fail(f"Local withdrawal or restoration did not finish: {records!r}")

        assert get("/api/workspace/capacity")["max_upload_bytes"] == limit
        assert storage() == (0, 0)
        before = (root / "manifest.json").read_bytes()
        blocked = upload("Over limit", b"x" * (limit + 1))
        assert blocked.status_code == 413
        assert (root / "manifest.json").read_bytes() == before
        assert storage() == (0, 0)

        real_copy = shutil.copyfile

        def out_of_space(source, target, **options):
            if Path(target).parent == root / "objects":
                Path(target).write_bytes(b"partial")
                raise OSError(errno.ENOSPC, "Fixture archive write exhausted capacity")
            return real_copy(source, target, **options)

        retry_id = uuid.uuid4()
        with monkeypatch.context() as exhausted:
            exhausted.setattr(shutil, "copyfile", out_of_space)
            full = upload("Bounded archive series A", team_doc, retry_id)
        assert full.status_code == 507
        assert b"Storage is full" in full.data
        assert (root / "manifest.json").read_bytes() == before
        assert not list((root / "objects").iterdir())

        first = upload("Bounded archive series A", team_doc, retry_id)
        second = upload("Bounded archive series B", team_doc)
        assert first.status_code == second.status_code == 201
        a, b = (response.get_json()["id"] for response in (first, second))
        assert a != b
        assert storage() == (1, len(team_doc))
        assert (root / "objects" / digest).read_bytes() == team_doc
        works = json.loads((root / "manifest.json").read_bytes())["works"]
        assert {work["files"][0]["sha256"] for work in works if work["id"] in (a, b)} == {digest}
        manifest_digest = hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest()
        assert verify(root) == count + 2

        trash = "/api/library/recently-deleted"
        assert client.post(trash, headers=auth, json={"kind": "work", "items": [a]}).status_code == 202
        [removed] = wait_for_trash(lambda records: len(records) == 1 and records[0]["state"] == "deleted")
        hidden = {work["id"] for work in get("/api/library")}
        assert len(hidden) == count + 1 and a not in hidden and b in hidden
        assert storage() == (1, len(team_doc))
        restore = client.post(f"{trash}/{removed['id']}/restore", headers=auth)
        assert restore.status_code == 202
        wait_for_trash(lambda records: not records)
        assert verify(root) == count + 2
        assert storage() == (1, len(team_doc))
        assert (root / "objects" / digest).read_bytes() == team_doc
        assert hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest() == manifest_digest

        server = make_server("127.0.0.1", 0, client.application, threaded=True, request_handler=QuietHandler)
        base = f"http://127.0.0.1:{server.server_port}"
        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            page = browser.new_page()
            page.goto(base + "/operator/library")
            page.fill("#key", operator)
            rows = page.locator("#items tr")
            started = time.perf_counter()
            with page.expect_response(lambda response: response.url == base + "/api/library") as listing:
                page.click("#load")
            expect(rows).to_have_count(100)
            initial_ms = (time.perf_counter() - started) * 1_000
            result = listing.value
            assert result.ok
            response_bytes = len(result.body())
            search = page.locator("#search")
            last_title = _work(count - 1)["title"]
            started = time.perf_counter()
            search.fill(last_title)
            expect(rows).to_have_count(1)
            expect(rows.first.locator(".work-title")).to_have_text(last_title)
            search_ms = (time.perf_counter() - started) * 1_000

        fixture_bytes = sum(path.stat().st_size for path in tmp_path.rglob("*") if path.is_file())
        assert fixture_bytes < 100_000_000
        print(f"archive rehearsal: works={count + 2}, objects=1, object_bytes={len(team_doc)}, "
              f"fixture_bytes={fixture_bytes}, library_response_bytes={response_bytes}, "
              f"browser_initial_ms={initial_ms:.1f}, browser_search_ms={search_ms:.1f}, "
              f"upload_limit_bytes={limit}, rejected_status={blocked.status_code}, "
              f"injected_archive_full_status={full.status_code}")

