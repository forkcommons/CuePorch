"""Exercise HDR viewing after Vimeo transfer, publication, and in-place preparation."""

from collections import Counter
from contextlib import ExitStack
import csv
from hashlib import sha256
from io import StringIO
import json
import re
import secrets

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from catalog import video_version_key
from cueporch import dump, verify, work_id
from demo_source import build_server
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from test_hdr_media import ffmpeg
from test_transfer_restart import wait_for


def test_vimeo_hdr_transfer_cutover_and_existing_cut(tmp_path, monkeypatch):
    source_dir = tmp_path / "vimeo"
    source_dir.mkdir()
    source = source_dir / "meeting.mp4"
    ffmpeg("-loglevel", "error", "-filter_threads", "2", "-f", "lavfi", "-i",
           "testsrc2=s=320x180:r=6:d=2,format=yuv420p10le",
           "-c:v", "libx265", "-preset", "ultrafast", "-tag:v", "hvc1",
           "-x265-params", "pools=none:frame-threads=2", "-color_range", "tv",
           "-colorspace", "bt2020nc", "-color_primaries", "bt2020", "-color_trc", "smpte2084",
           "-metadata", "comment=PRIVATE_ORIGINAL_COMMENT", source)
    original = source.read_bytes()
    digest = sha256(original).hexdigest()
    root = tmp_path / "library"
    (root / "objects").mkdir(parents=True)
    (root / "objects" / digest).write_bytes(original)
    old_id = work_id("station", "vimeo", "99")
    old = dict(id=old_id, provider="vimeo", source_id="99", title="Earlier portfolio migration",
               source_url="https://vimeo.com/99", source_privacy="anybody", source_embed_policy="public",
               disposition="original recovered", version_saved_at="2020-01-01T00:00:00Z",
               versions_history=[], files=[dict(role="original", format="mp4", sha256=digest, bytes=len(original))])
    old_key = video_version_key(old)
    manifest = root / "manifest.json"
    dump(manifest, dict(schema=1, institution="station", works=[old]))

    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: lambda: None)
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    database = tmp_path / "workspace.sqlite"
    with ExitStack() as stack:
        vimeo = stack.enter_context(build_server(source_dir, hdr_fixture=True))
        stack.enter_context(service_worker(vimeo))
        requests = Counter()
        original_get = vimeo.RequestHandlerClass.do_GET

        def count_request(handler):
            requests[handler.path] += 1
            original_get(handler)

        monkeypatch.setattr(vimeo.RequestHandlerClass, "do_GET", count_request)
        app = create_app(root, database, operator, "station", simulation=f"http://127.0.0.1:{vimeo.server_port}")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        client = app.test_client()

        def transfer(dry=False):
            started = client.post("/api/migration", headers=auth, json={"dry_run": dry})
            assert started.status_code == 202, started.text

            def terminal():
                state = client.get("/api/migration", headers=auth).json
                return state if state["state"] not in ("waiting", "running") else None

            result = wait_for(terminal, "Vimeo transfer")
            assert result["state"] == ("inventoried" if dry else "transferred"), result

        transfer(dry=True)
        with monkeypatch.context() as settings:
            settings.setattr("catalog.prepare_hdr_playback", lambda *args, **kwargs: None)
            transfer()
            staged = json.loads((database.parent / "workspace-vimeo" / "manifest.json").read_text(encoding="utf8"))
            assert staged["works"][0]["hdr_status"] == "HDR preparation failed"
            assert requests["/media/71.mp4"] == 1
        transfer()
        uid = work_id("station", "vimeo", "71")
        report = client.get("/api/migration/reconciliation.csv", headers=auth)
        rows = {row["source_id"]: row for row in csv.DictReader(StringIO(report.text))}
        assert rows["71"]["hdr_viewing"] == "HDR ready"
        assert rows["72"]["hdr_viewing"] == rows["73"]["hdr_viewing"] == "Original unavailable"
        assert client.get(f"/watch/work/{uid}").status_code == 404
        catalog = "/api/migration/public-catalog"
        restored = client.post(catalog, headers=auth, json={"works": [uid]})
        assert restored.status_code == 200, restored.text
        assert restored.json["items"][0]["state"] == "existing"

        watch = client.get(f"/watch/work/{uid}")
        assert watch.status_code == 200
        assert 'controlslist="nodownload"' in watch.text
        hdr = re.search(r'data-archive-hdr="([^"]+)"', watch.text)[1]
        sdr = re.search(r'src="(/shared-video/[^"]+)"', watch.text)[1]
        embed = client.get(f"/embed/work/{uid}", headers={"Sec-Fetch-Dest": "iframe"})
        assert embed.status_code == 200 and 'data-archive-hdr=' in embed.text
        for url in (hdr, sdr):
            assert client.get(url + "?download=1").status_code == 403
        assert client.get(f"/objects/{digest}").status_code == 404
        assert client.post(f"/api/library/work/{uid}/ticket", json={"sha256": digest}).status_code == 403
        for url, dst, color in ((hdr, "view.webm", b"bt2020nc/bt2020/smpte2084"),
                                (sdr, "view.mp4", b"bt709")):
            received = client.get(url)
            assert received.status_code == 200 and received.data != original
            target = tmp_path / dst
            target.write_bytes(received.data)
            decoded = ffmpeg("-i", target, "-vf", "showinfo", "-frames:v", "2", "-f", "null", "-").stderr
            assert color in decoded and b"PRIVATE_ORIGINAL_COMMENT" not in decoded
            if url == hdr:
                assert b"vp9 (Profile 2)" in decoded and b"yuv420p10le" in decoded

        assert requests["/media/71.mp4"] == 1
        transfer_root = database.parent / "workspace-vimeo"
        staged = json.loads((transfer_root / "manifest.json").read_text(encoding="utf8"))
        staged_hdr = next(item for item in staged["works"][0]["files"] if item["role"] == "hdr_playback")
        (transfer_root / "objects" / staged_hdr["sha256"]).unlink()
        transfer()
        assert requests["/media/71.mp4"] == 1
        assert verify(transfer_root) == 3
        assert client.get(hdr, headers={"Range": "bytes=0-127"}).status_code == 206
        recorded = client.get("/api/migration?page=1", headers=auth).json["works"]
        revision = next(row["catalog_restore_revision"] for row in recorded if row["id"] == uid)
        withdrawn = client.delete(catalog, headers=auth, json={"revisions": {uid: revision}})
        assert withdrawn.json["items"][0]["state"] == "private"
        assert client.get(hdr, headers={"Range": "bytes=0-127"}).status_code == 404

        endpoint = f"/api/library/work/{old_id}/versions"
        assert client.post(endpoint + "/prepare-hdr", json={"current": old_key}).status_code == 403
        assert client.post(endpoint + "/prepare-hdr", headers=auth, json={"current": "stale"}).status_code == 409
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        with sync_playwright() as pw, chromium(pw) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
            page.goto(f"http://127.0.0.1:{server.server_port}/operator/library?work={old_id}&action=versions")
            page.get_by_role("button", name="Prepare HDR from retained original").click()
            expect(page.get_by_role("dialog").get_by_role("status", name="")).to_contain_text("HDR ready")
        assert client.post(endpoint + "/prepare-hdr", headers=auth, json={"current": old_key}).json == {
            "hdr_status": "HDR ready"
        }
        works = {work["id"]: work for work in json.loads(manifest.read_text(encoding="utf8"))["works"]}
        assert works[uid]["source_privacy_details"]["download"] is False
        assert works[uid]["source_license"] == "by"
        assert video_version_key(works[old_id]) == old_key
        assert works[old_id]["version_saved_at"] == old["version_saved_at"]
        assert works[old_id]["versions_history"] == old["versions_history"]
        for item in (works[uid], works[old_id]):
            assert next(file["sha256"] for file in item["files"] if file["role"] == "original") == digest
            assert {file["role"] for file in item["files"]} >= {"original", "sdr_playback", "hdr_playback"}
        assert (root / "objects" / digest).read_bytes() == original
        assert verify(root) == 4
        assert client.put(f"/api/library/work/{old_id}/source-privacy", headers=auth, json={}).status_code == 200
        old_watch = client.get(f"/watch/work/{old_id}")
        old_hdr = re.search(r'data-archive-hdr="([^"]+)"', old_watch.text)[1]
        assert client.get(old_hdr).status_code == 200
        protected = client.put(f"/api/library/work/{old_id}/protected-playback", headers=auth | {"X-CuePorch-Team": "1"},
                               json={"action": "enable"})
        assert protected.status_code in (200, 202)
        assert client.get(old_hdr).status_code == 404
        assert client.post(endpoint + "/prepare-hdr", headers=auth, json={"current": old_key}).status_code == 409
