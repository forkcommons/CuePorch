import hashlib
import io
import json
import re
import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from library_trash import process
from test_drive_import import QuietHandler, service_worker
from test_large_library_inventory import _inventory, _work
from test_library_recording_audio import make_fixture


LIBRARY = "/api/library/page"
TRASH = "/api/library/recently-deleted"
TEAM = {"Authorization": "Bearer team-session", "X-CuePorch-Team": "1"}


def test_paged_bulk_move_delete_and_restore(tmp_path):
    count = 305
    media = tmp_path / "clip.mp4"
    make_fixture(media)
    clip = media.read_bytes()
    with _inventory(tmp_path, count, local_worker=True) as inventory:
        client, root = inventory["client"], inventory["root"]
        operator = inventory["operator"]
        auth = {"Authorization": "Bearer " + operator}
        viewer = client.application.test_client()
        invite = client.post("/api/team/invitations", headers=auth | {"X-CuePorch-Team": "1"},
                             json={"email": "viewer@example.test", "role": "viewer"})
        assert invite.status_code == 201, invite.text
        joined = viewer.post("/api/team/join", headers=TEAM,
                             json={"invitation": urlsplit(invite.json["path"]).fragment,
                                   "name": "Viewer", "password": "Private fixture phrase 426!"})
        assert joined.status_code == 201, joined.text
        assert viewer.get("/api/team/account").json["role"] == "viewer"

        def call(method, path, payload, expected):
            response = client.open(path, method=method, headers=auth, json=payload)
            assert response.status_code == expected, response.text
            return response.json

        def upload(title, visibility):
            response = client.post("/api/library/uploads", headers=auth, data={
                "file": (io.BytesIO(clip), title + ".mp4"),
                "upload_id": str(uuid4()),
                "privacy": json.dumps({"visibility": visibility, "embed": "anywhere", "download": False}),
            })
            assert response.status_code == 201, response.text
            return response.json["id"]

        public = upload("Archive public screening", "public")
        held = upload("Archive held screening", "public")
        unlisted = upload("Archive unlisted screening", "unlisted")
        screening = {uid: "/watch/work/" + uid for uid in (public, held, unlisted)}
        share = client.get(f"/api/library/work/{unlisted}/privacy", headers=auth).json["watch"]
        private_url = urlsplit(share)
        private_path = private_url.path + "?" + private_url.query

        def media_url(path):
            view = viewer.get(path)
            assert view.status_code == 200, view.text
            return re.search(r'src="(/shared-video/[^"]+)"', view.text).group(1)

        public_media = media_url(screening[public])
        held_media = media_url(screening[held])
        private_media = media_url(private_path)
        def playback(path):
            response = viewer.get(path, headers={"Range": "bytes=0-511"})
            assert response.status_code == 206 and len(response.data) == 512
            assert viewer.get(path + "?download=1").status_code == 403
            return response.data

        public_bytes = playback(public_media)
        private_bytes = playback(private_media)
        playback(held_media)
        assert viewer.get(screening[unlisted]).status_code == 404

        complaint = call("POST", f"/api/works/{held}/complaints", {"details": "Fixture screening hold"}, 201)
        call("POST", "/api/cases/" + complaint["case"],
             {"kind": "decision", "details": "Hold screening during rights review", "suspend_screenings": True}, 204)
        assert viewer.get(held_media).status_code == 404

        protected = _work(count - 1)
        call("PUT", f"/api/routes/meeting/{protected['id']}",
             {"revision": "protected", "destination": "https://media.example/videos/embed/fixture",
              "public_authorized": True, "public_record": True}, 200)
        folder = call("POST", "/api/library/folders",
                      {"name": "Curated batch", "parent": None, "color": "#135462"}, 201)["id"]
        manifest_digest = hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest()

        move_works = [_work(i) for i in (*range(0, 17), *range(100, 117), *range(200, 216))]
        delete_works = [_work(i) for i in (*range(25, 41), *range(125, 141), *range(225, 240))]
        delete_works.extend([
            {"id": public, "title": "Archive public screening"},
            {"id": held, "title": "Archive held screening"},
            {"id": unlisted, "title": "Archive unlisted screening"},
        ])
        move_ids = {w["id"] for w in move_works}
        delete_ids = {w["id"] for w in delete_works}
        initial_ids = {_work(i)["id"] for i in range(count)} | {public, held, unlisted}
        assert len(move_ids) == len(delete_ids) == 50 and not move_ids & delete_ids

        def list_ids(query=""):
            ids = set()
            page = 1
            while True:
                result = client.get(f"{LIBRARY}?page={page}" + query, headers=auth).json
                ids.update(work["id"] for work in result["items"])
                if page * result["page_size"] >= result["total"]:
                    assert len(ids) == result["total"]
                    return ids
                page += 1

        server = make_server("127.0.0.1", 0, client.application, threaded=True, request_handler=QuietHandler)
        base = f"http://127.0.0.1:{server.server_port}"
        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            page = browser.new_page()
            page.set_default_timeout(10_000)
            page.goto(base + "/operator/library")
            page.get_by_label("Operator credential").fill(operator)
            page.get_by_role("button", name="Load library").click()
            tree = page.get_by_role("navigation", name="Folders")
            range_text = page.locator("#workRange")

            def select_works(works, remaining):
                titles = {w["title"] for w in works}
                expect(range_text).to_have_text(f"Showing 1\u2013100 of {remaining}")
                for position in range(0, remaining, 100):
                    last = min(position + 100, remaining)
                    expect(range_text).to_have_text(f"Showing {position + 1}\u2013{last} of {remaining}")
                    for title in titles.intersection(page.locator("#items .work-title").all_text_contents()):
                        page.get_by_role("checkbox", name=f"Select {title}", exact=True).check()
                        titles.remove(title)
                    if last != remaining:
                        page.locator("#workNext").click()
                assert not titles

            select_works(move_works, count + 3)
            page.locator("#destination").select_option(folder)
            with page.expect_response(lambda response: response.url == base + "/api/library/placement") as move:
                page.get_by_role("button", name="Move selected", exact=True).click()
            assert move.value.status == 204
            assert set(move.value.request.post_data_json["works"]) == move_ids
            assert len(move.value.request.post_data_json["works"]) == 50
            expect(page.locator("#result")).to_have_text("Moved 50 works.")
            expect(range_text).to_have_text(f"Showing 201\u2013{count + 3 - 50} of {count + 3 - 50}")
            assert list_ids() == initial_ids - move_ids
            assert list_ids("&folder=" + folder) == move_ids

            page.get_by_role("button", name="First page", exact=True).click()
            select_works(delete_works, count + 3 - 50)
            protect = page.get_by_role("checkbox", name=f"Select {protected['title']}", exact=True)
            protect.check()
            delete = page.get_by_role("button", name="Delete selected", exact=True)
            page.once("dialog", lambda dialog: dialog.accept())
            with page.expect_response(lambda response: response.url == base + TRASH) as denied:
                delete.click()
            assert denied.value.status == 409
            assert "A designated public record must remain available." in denied.value.text()
            assert client.get(TRASH, headers=auth).json == []
            assert list_ids() == initial_ids - move_ids
            assert viewer.get(public_media).status_code == 200

            protect.uncheck()
            page.once("dialog", lambda dialog: dialog.accept())
            with page.expect_response(lambda response: response.url == base + TRASH) as deleted:
                delete.click()
            assert deleted.value.status == 202
            ids = deleted.value.request.post_data_json["items"]
            assert len(ids) == 50 and set(ids) == delete_ids
            expect(range_text).to_have_text(f"Showing 201\u2013{count + 3 - 100} of {count + 3 - 100}")
            assert list_ids() == initial_ids - move_ids - delete_ids
            assert list_ids("&folder=" + folder) == move_ids
            assert client.get(f"{LIBRARY}?work={protected['id']}", headers=auth).status_code == 200
            assert all(viewer.get(path).status_code == 404 for path in (public_media, held_media, private_media))

            tree.get_by_role("button", name="Recently deleted", exact=True).click()
            expect(page.locator("#trashItems tr")).to_have_count(50)
            for work in delete_works[-3:]:
                title = work["title"]
                restore = page.get_by_role("button", name=f"Restore {title}", exact=True)
                expect(restore).to_be_visible()
                record = next(item for item in client.get(TRASH, headers=auth).json if item["title"] == title)
                route = f"{TRASH}/{record['id']}/restore"
                assert viewer.post(route, headers=TEAM).status_code == 403
                assert client.application.test_client().post(route).status_code == 403
                with page.expect_response(lambda response: response.url == base + route) as restored:
                    restore.click()
                assert restored.value.status == 202
                expect(page.locator("#trashItems tr").filter(has_text=title)).to_have_count(0)

        assert list_ids() == (initial_ids - move_ids - delete_ids) | {public, held, unlisted}
        assert list_ids("&folder=" + folder) == move_ids
        assert len(client.get(TRASH, headers=auth).json) == 47
        assert viewer.get(screening[unlisted]).status_code == 404
        assert viewer.get(screening[held]).status_code == 404
        assert viewer.get(held_media).status_code == 404
        assert playback(media_url(screening[public])) == public_bytes
        assert playback(media_url(private_path)) == private_bytes
        assert hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest() == manifest_digest


def test_restore_keeps_held_remote_copy_private(tmp_path):
    origin = "https://media.example"
    with _inventory(tmp_path, 2) as inventory:
        client, root = inventory["client"], inventory["root"]
        auth = {"Authorization": "Bearer " + inventory["operator"]}
        manifest = root / "manifest.json"
        catalog = json.loads(manifest.read_bytes())
        healthy, held = catalog["works"]
        receipts = tmp_path / "receipts"
        receipts.mkdir()
        remote = {work["id"]: f"remote-{i}" for i, work in enumerate(catalog["works"])}
        for work in catalog["works"]:
            work.update(source_privacy="public", source_embed_policy="anywhere")
            (receipts / (work["id"] + ".json")).write_text(json.dumps({
                "work": work["id"], "video": remote[work["id"]], "visibility": "public",
                "provider": origin, "account": 1,
            }))
        manifest.write_text(json.dumps(catalog), encoding="utf-8")

        writes = []
        peer = SimpleNamespace(user={"id": 1}, set_public=lambda video, public: writes.append((video, public)))

        def connect(host):
            assert host == origin
            return peer

        @contextmanager
        def tx():
            con = sqlite3.connect(tmp_path / "workspace.sqlite")
            con.row_factory = sqlite3.Row
            try:
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    yield con
            finally:
                con.close()

        with tx() as con:
            for work in catalog["works"]:
                uid = work["id"]
                con.execute("INSERT INTO publication_job VALUES(?,?,?,1,0,'playable',?,NULL,'work')",
                            (uid, uid, "fixture", remote[uid]))
                con.execute("INSERT INTO route VALUES('work',?,?,?,0,?)",
                            (uid, origin + "/videos/embed/" + remote[uid], work["title"], uid))

        batch = client.post(TRASH, headers=auth, json={"kind": "work", "items": list(remote)})
        assert batch.status_code == 202 and batch.json == {"queued": 2}
        process(tx, receipts, origin, root, connect)
        assert sorted(writes) == [(video, False) for video in sorted(remote.values())]

        complaint = client.post(f"/api/works/{held['id']}/complaints", json={"details": "Fixture screening hold"})
        assert complaint.status_code == 201
        suspended = client.post(f"/api/cases/{complaint.json['case']}", headers=auth, json={
            "kind": "decision", "details": "Do not reopen screenings", "suspend_screenings": True,
        })
        assert suspended.status_code == 204
        restored = client.get(TRASH, headers=auth).json
        assert len(restored) == 2 and all(row["state"] == "deleted" for row in restored)
        for row in restored:
            assert client.post(f"{TRASH}/{row['id']}/restore", headers=auth).status_code == 202
        writes.clear()
        process(tx, receipts, origin, root, connect)
        assert sorted(writes) == [(remote[healthy["id"]], True), (remote[held["id"]], False)]
        assert client.get(TRASH, headers=auth).json == []
        assert client.get(f"/watch/work/{healthy['id']}").status_code == 200
        assert client.get(f"/watch/work/{held['id']}").status_code == 404
