"""Copy event archive destinations and exercise private retained playback."""

from contextlib import ExitStack, closing, nullcontext
from datetime import datetime, timedelta, timezone
import json
import secrets
import sqlite3
from types import SimpleNamespace

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import checksum, dump
from event_library_recordings import Recordings
from event_media import HLS_PREFIXES
from institution import create_app
from media_tools import LOCAL_FFMPEG, run_media
from test_drive_import import QuietHandler, service_worker
from test_event_recording_api import _create_credential
from test_library_recording_audio import make_fixture


def test_event_archive_folder_copy_retention_and_deleted_fallback(tmp_path, monkeypatch):
    origin = "https://events.test"
    remote_origin = "https://peer.example"
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", origin)
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *_: None)
    monkeypatch.setattr(Recordings, "scan", lambda self: self.stopping.wait())
    monkeypatch.setattr(Recordings, "scan_replays", lambda self: self.stopping.wait())
    recorders = []
    start_recordings = Recordings.__init__

    def remember_recorder(recorder, *args):
        start_recordings(recorder, *args)
        recorders.append(recorder)

    monkeypatch.setattr(Recordings, "__init__", remember_recorder)
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    dump(collection / "manifest.json", dict(institution="station", schema=1, works=[]))
    database = tmp_path / "institution.sqlite"
    operator = secrets.token_urlsafe(32)
    headers = {"X-CuePorch-Team": "1", "Origin": origin}
    auth = headers | {"Authorization": "Bearer " + operator}
    app = create_app(collection, database, operator, "station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        client = app.test_client()

        def api(method, path, *, code=200, **kwargs):
            response = client.open(path, method=method, base_url=origin, headers=auth, **kwargs)
            assert response.status_code == code, response.get_data(as_text=True)
            return response.get_json()

        def folder(name, parent=None):
            return api("POST", "/api/library/folders", code=201,
                       json=dict(name=name, parent=parent, color="#556677"))["id"]

        parent = folder("Programs")
        original_folder = folder("Series A", parent)
        destination = folder("Series B", parent)
        api("PUT", f"/api/library/folders/{destination}/privacy",
            json=dict(enabled=True, visibility="public", embed="anywhere"))
        time = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        draft = dict(title="Original program", slug="original-program", type="live",
                     visibility="private", latency="standard", save_replay=True,
                     schedule=dict(timezone="UTC", repeat="none",
                     start=(time - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M"),
                     end=(time - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M")))
        route = "/api/live-events"
        original = api("POST", route, code=201, json=draft | {"archive_folder": original_folder})
        assert original["archive_folder"] == original_folder
        inherited = api("POST", route, code=201, json=draft | {
            "slug": "api-copy", "reuse_event": original["id"],
        })
        assert inherited["archive_folder"] == original_folder
        reader = _create_credential(client, origin, operator, ["read", "schedule"])
        scoped_headers = {"Authorization": "Bearer " + reader["token"]}
        scoped = "/api/v1/live-events"
        listed = client.get(scoped, headers=scoped_headers, base_url=origin).get_json()
        assert "archive_folders" not in listed and "archive_folder" not in listed["events"][0]
        denied = client.post(scoped, headers=scoped_headers, base_url=origin,
                             json=draft | {"slug": "denied-copy", "archive_folder": destination})
        assert denied.status_code == 403

        invitation = api("POST", "/api/team/invitations", code=201,
                         json={"email": "archive-viewer@example.test", "role": "viewer"})
        member = app.test_client()
        joined = member.post("/api/team/join", base_url=origin, headers=headers,
                             json=dict(invitation=invitation["path"].split("#", 1)[1], name="Read-only viewer",
                                       password="Archive folder source fixture passphrase"))
        assert joined.status_code == 201, joined.get_data(as_text=True)
        assert member.get(route, base_url=origin, headers=headers | {"Authorization": "Bearer team-session"}).status_code == 403

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        with service_worker(server), sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
            page.goto(f"http://127.0.0.1:{server.server_port}/operator/live-events")
            page.get_by_role("button", name="New event", exact=True).click()
            page.locator("#eventMode").select_option("reuse")
            page.locator("#eventPreset").select_option(original["id"])
            choice = page.get_by_label("Library recording folder")
            expect(choice).to_have_value(original_folder)
            expect(choice.locator("option:checked")).to_have_text("Programs / Series A")
            choice.select_option(destination)
            form = page.locator("#newEventForm")
            form.locator('[name="title"]').fill("Copied program")
            form.locator('[name="slug"]').fill("copied-program")
            form.locator('[name="start"]').fill(draft["schedule"]["start"])
            form.locator('[name="end"]').fill(draft["schedule"]["end"])
            form.get_by_role("button", name="Save event", exact=True).click()
            expect(form).to_be_hidden()
        events = api("GET", route)["events"]
        by_slug = {event["slug"]: event for event in events}
        copied = by_slug["copied-program"]
        assert copied["archive_folder"] == destination
        assert by_slug["original-program"]["archive_folder"] == original_folder
        copied_path = f"{route}/{copied['id']}"
        moved = api("PUT", copied_path, json=copied["event"] | {
            "revision": copied["revision"], "archive_folder": None,
        })
        assert moved["archive_folder"] is None
        api("PUT", copied_path, code=409, json=copied["event"] | {
            "revision": copied["revision"], "archive_folder": destination,
        })
        copied = api("PUT", copied_path, json=moved["event"] | {
            "revision": moved["revision"], "archive_folder": destination,
        })
        assert copied["archive_folder"] == destination
        assert api("GET", f"{route}/{original['id']}")["archive_folder"] == original_folder

        api("POST", "/api/library/recently-deleted", code=202,
            json={"kind": "folder", "items": [original_folder]})
        assert original_folder not in {item["id"] for item in api("GET", route)["archive_folders"]}
        api("POST", route, code=404, json=draft | {"slug": "invalid-folder", "archive_folder": original_folder})
        root_copy = api("POST", route, code=201, json=draft | {
            "slug": "root-copy", "reuse_event": original["id"],
        })
        assert root_copy["archive_folder"] is None

        source = tmp_path / "host-recording.mp4"
        make_fixture(source)
        payload = source.read_bytes()
        [recorder] = recorders
        recorder.directory.mkdir()
        recorder.media = SimpleNamespace(metadata=lambda host, remote: {
            "privacy": {"id": 3}, "state": {"id": 1}, "isLive": False,
            "streamingPlaylists": [{"type": 1, "files": [{
                "size": len(payload), "hasVideo": True, "hasAudio": True, "resolution": {"id": 90},
                "fileUrl": remote_origin + HLS_PREFIXES[0] + remote + "/video.mp4",
            }]}],
        }, read=lambda *args, **kwargs: nullcontext(SimpleNamespace(iter_content=lambda _: iter([payload]))))
        for event, expected in ((copied, destination), (original, None)):
            uid = event["id"]
            [slot] = event["occurrences"]
            opens = slot["id"]
            with closing(sqlite3.connect(database, timeout=10)) as db, db:
                db.execute("INSERT INTO live_occurrence VALUES(?,?,?,?,'replay')", (uid, opens, remote_origin, uid))
            selected = recorder.next_job()
            assert selected["event"] == uid
            recorder.process(selected)
            result = api("GET", f"{route}/{uid}/{opens}/library-recording")
            assert result["state"] == "ready", result
            recording = result["work"]
            item = api("GET", f"/api/library/work/{recording}")
            assert item["source_privacy"] == "private" and item["watch"] is None
            assert client.get("/watch/work/" + recording, base_url=origin).status_code == 404
            member_media = f"/team/video/{recording}/media"
            assert member.get(member_media, base_url=origin).status_code == 404
            if expected:
                viewer = joined.get_json()["id"]
                api("PUT", f"/api/team/members/{viewer}/folders/{destination}", code=204, json={"permission": "view"})
                assert member.get(member_media, base_url=origin).status_code == 200
                assert client.get(member_media, base_url=origin).status_code != 200
            assert api("POST", f"{route}/{uid}/{opens}/library-recording") == result
            with closing(sqlite3.connect(database)) as db:
                placed = db.execute("SELECT folder FROM library_placement WHERE work=?", (recording,)).fetchone()
                assert placed == ((expected,) if expected else None)
            [asset] = item["files"]
            media = collection / "objects" / asset["sha256"]
            assert checksum(media) == asset["sha256"]
            decoded = run_media([*LOCAL_FFMPEG, "-v", "error", "-i", str(media), "-map", "0:v",
                                 "-map", "0:a:0", "-map", "0:a:1", "-f", "null", "-"], timeout=15)
            assert decoded.returncode == 0, decoded.stderr
        assert recorder.next_job() is None
