"""Exercise protected watch delivery over real HTTP with temporary EME licenses."""

from contextlib import ExitStack, closing
from hashlib import sha256
from io import BytesIO
import json
import re
import secrets
import sqlite3
from threading import Event
from time import monotonic, sleep, time
from unittest.mock import Mock, patch
from urllib.parse import urljoin

from PIL import Image
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from catalog import version_snapshot, video_version_key
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from test_protected_dash_media import build_fixture
from test_vod_region_handoff import _Peer, _tx
import library_peer_handoff
import library_protected_media as protected
import social_publication


US = {"X-CuePorch-Region": "US"}
CA = {"X-CuePorch-Region": "CA"}
TEAM = {"X-CuePorch-Team": "1"}


def wait_state(read, state, timeout=25):
    until = monotonic() + timeout
    while monotonic() < until:
        current = read()
        if current.get("state") == state:
            return current
        sleep(.1)
    raise AssertionError((state, current))


def test_protected_playback_pipeline(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_ANALYTICS_PROXIES", "127.0.0.1")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "library"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    db = tmp_path / "workspace.sqlite"
    source = tmp_path / "video.mp4"
    build_fixture(source)
    historical_source = tmp_path / "historical.mp4"
    build_fixture(historical_source, color="0x2040dd")
    operator = secrets.token_urlsafe(32)
    auth = TEAM | {"Authorization": "Bearer " + operator}
    origin = "https://peer.example"
    receipts = tmp_path / "workspace-receipts"
    receipts.mkdir()

    def serve(stack):
        app = create_app(root, db, operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        return app.test_client(), f"http://127.0.0.1:{server.server_port}"

    def render(page, address, *, historical=False):
        with page.expect_response(lambda response: response.url.endswith("/license") and response.status == 200) as license_reply:
            page.goto(address)
            page.locator("video").evaluate("""video => {
                window.rendered = 0;
                function frame() { window.rendered++; video.requestVideoFrameCallback(frame); }
                video.requestVideoFrameCallback(frame);
                video.play().catch(() => {});
            }""")
        page.wait_for_function("window.rendered >= 4", timeout=15000)
        with Image.open(BytesIO(page.locator("video").screenshot())) as pixels:
            red, green, blue = pixels.convert("RGB").getpixel((pixels.width // 2, pixels.height // 2))
        if historical:
            assert blue > 170 and red < 65 and 30 <= green <= 95
        else:
            assert red > 170 and green < 65 and 30 <= blue <= 95
        config = json.loads(page.locator("#protectedPlayback").text_content())
        assert page.locator("video").evaluate("video => video.currentSrc.startsWith('blob:')")
        assert "no-store" in license_reply.value.headers["cache-control"]
        return config, license_reply.value.request.post_data_json

    def view(browser, base, watch):
        context = browser.new_context(extra_http_headers=US)
        config, license_message = render(context.new_page(), base + watch)
        return context, config, license_message

    with sync_playwright() as playwright, chromium(
        playwright, args=["--autoplay-policy=no-user-gesture-required"]
    ) as browser:
        with ExitStack() as stack:
            client, base = serve(stack)
            privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": True}
            with source.open("rb") as stream:
                upload = client.post("/api/library/uploads", headers=auth, data={
                    "file": (stream, "Protected playback.mp4", "video/mp4"),
                    "upload_id": secrets.token_hex(16), "privacy": json.dumps(privacy),
                }, content_type="multipart/form-data")
            assert upload.status_code in (200, 201, 202), upload.get_data(as_text=True)
            uid = upload.get_json()["id"]
            manifest = root / "manifest.json"
            catalog = json.loads(manifest.read_text(encoding="utf-8"))
            uploaded = catalog["works"][0]
            prior_cut = version_snapshot(uploaded)
            prior_bytes = historical_source.read_bytes()
            prior_digest = sha256(prior_bytes).hexdigest()
            (root / "objects" / prior_digest).write_bytes(prior_bytes)
            prior_cut["files"] = [dict(item, sha256=prior_digest, bytes=len(prior_bytes))
                                  if item["role"] in ("original", "playback") else item for item in prior_cut["files"]]
            uploaded["versions_history"] = [prior_cut]
            manifest.write_text(json.dumps(catalog), encoding="utf-8")
            historical = video_version_key(prior_cut)
            watch = "/watch/work/" + uid
            prefix = "/api/library/work/" + uid
            control = prefix + "/protected-playback"
            assert client.put(prefix + "/privacy", headers=auth, json=privacy).status_code == 200
            assert client.put(prefix + "/regions", headers=auth, json={"mode": "allow", "areas": ["US"]}).status_code == 200
            clear_watch = client.get(watch, headers=US).get_data(as_text=True)
            clear = re.search(r'src="(/shared-video/[^"#]+)', clear_watch)[1]
            assert client.get(clear, headers=US).status_code == 200
            links = prefix + "/file-links"
            direct = wait_state(lambda: client.get(links, headers=auth).get_json(), "available")
            assert client.post(links, headers=auth, json={"version": direct["version"]}).status_code in (200, 202)
            direct = wait_state(lambda: client.get(links, headers=auth).get_json(), "ready", 45)
            prior = [clear, direct["dash"], direct["hls"], direct["files"][0]["play"]]
            preview = client.post(prefix + "/timeline/preview", headers=auth, json={"cut": direct["version"]})
            assert preview.status_code == 200
            prior.append(preview.get_json()["preview"])
            preview = client.post(prefix + "/timeline/preview", headers=auth, json={"cut": historical})
            assert preview.status_code == 200
            prior.append(preview.get_json()["preview"])
            assert all(client.get(path, headers=US).status_code == 200 for path in prior)
            assert client.put(control, headers=TEAM, json={"action": "enable"}).status_code == 403

            team = client.post("/api/team/invitations", headers=auth, json={"email": "admin@example.test", "role": "admin"})
            admin = client.application.test_client()
            assert admin.post("/api/team/join", headers=TEAM, json={
                "invitation": team.get_json()["path"].split("#", 1)[1], "name": "Administrator",
                "password": "Source test administrator password",
            }).status_code == 201
            assert admin.put(control, headers=TEAM | {"Authorization": "Bearer team-session"},
                             json={"action": "enable"}).status_code == 403

            invitation = client.post("/api/team/invitations", headers=auth, json={
                "email": "viewer@example.test", "role": "viewer",
            })
            viewer = client.application.test_client()
            joined = viewer.post("/api/team/join", headers=TEAM, json={
                "invitation": invitation.get_json()["path"].split("#", 1)[1], "name": "View-only teammate",
                "password": "Source test viewer password",
            })
            assert joined.status_code == 201 and joined.get_json()["role"] == "viewer"
            viewer_id = joined.get_json()["id"]
            assert client.put(f"/api/team/members/{viewer_id}/works/{uid}", headers=auth,
                              json={"permission": "view"}).status_code == 204
            team_media = f"/team/video/{uid}/media"
            assert viewer.get(team_media, headers=US, buffered=True).status_code == 200

            review_password = "Festival review password"
            review_options = {"name": "Review fixture", "allow_download": True,
                              "allow_versions": True, "password": review_password}
            review = client.post(prefix + "/review-links", headers=auth, json=review_options)
            assert review.status_code == 201
            standalone = review.get_json()["path"]
            current_only = client.post(prefix + "/review-links", headers=auth, json=dict(
                review_options, allow_versions=False, password="",
            ))
            assert current_only.status_code == 201
            current_only = current_only.get_json()["path"]
            folder = client.post("/api/library/folders", headers=auth,
                                 json={"name": "Review folder", "color": "#75198a"}).get_json()["id"]
            assert client.put("/api/library/placement", headers=auth,
                              json={"works": [uid], "folder": folder}).status_code == 204
            review = client.post(f"/api/library/folders/{folder}/review-links", headers=auth, json=review_options)
            assert review.status_code == 201
            folder_path = review.get_json()["path"]
            for path in (standalone, folder_path):
                assert client.post(path + "/unlock", headers=US, data={"password": review_password}).status_code == 303
            child = client.get(f"{folder_path}/item/{uid}", headers=US)
            assert child.status_code == 303
            review_media = []
            history_query = "?version=" + historical
            for path in (standalone, child.headers["Location"]):
                for query in ("", history_query):
                    response = client.get(path + query, headers=US)
                    assert response.status_code == 200
                    page = response.get_data(as_text=True)
                    media = re.search(r'src="(/review/[^"]+/media/[^"]+)"', page)[1]
                    frames = re.search(r'data-frames="(/review/[^"]+/frames/[^"]+)"', page)[1]
                    review_media.extend((media, f"{media}?download=1", f"{frames}?at=0"))
            assert all(client.get(path, headers=US, buffered=True).status_code == 200 for path in review_media)

            job, video_id = secrets.token_hex(16), "hosted-fixture"
            scheduled = secrets.token_hex(16)
            social_job = "facebook-" + secrets.token_hex(16)
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("""INSERT INTO publication_job(id,work,revision,want_public,scheduled,status,remote,error,kind)
                    VALUES(?,?,?,1,0,'failed',NULL,'RemoteError','work')""", (job, uid, secrets.token_hex(16)))
                con.execute("""INSERT INTO publication_job(id,work,revision,want_public,scheduled,status,remote,error,kind)
                    VALUES(?,?,?,1,?,'queued',NULL,NULL,'work')""", (scheduled, uid, secrets.token_hex(16), time() + 60))
                con.execute("INSERT INTO action(id,step,status,payload,created) VALUES(?,'publication','eligible','{}',0)",
                            (social_job,))
                con.execute("""INSERT INTO social_publication(id,provider,connection,actor,work,cut,
                    sha256,bytes,media_type,metadata,due) VALUES(?,'facebook','rev','operator',?,'old',
                    ?,10,'video/mp4','{"visibility":"public"}',0)""", (social_job, uid, "1" * 64))
            operator_page = browser.new_page()
            operator_page.goto(base + "/operator/videos/" + uid + "/protected-playback")
            operator_page.get_by_label("Installation credential").fill(operator)
            operator_page.get_by_role("button", name="Open protected playback").click()
            operator_page.get_by_role("button", name="Enable protection").click()
            expect(operator_page.get_by_role("status")).to_contain_text("Restore the original publishing receipt")
            with closing(sqlite3.connect(db)) as con:
                assert con.execute("SELECT status FROM publication_job WHERE id=?", (scheduled,)).fetchone() == ("superseded",)
            assert all(client.get(path, headers=US).status_code == 404 for path in prior)
            for path in review_media:
                denied = client.get(path, headers=US | {"Range": "bytes=0-100"})
                assert denied.status_code == 404 and not denied.data and denied.cache_control.no_store
            denied = viewer.get(team_media, headers=US | {"Range": "bytes=0-100"})
            assert denied.status_code == 404 and not denied.data and denied.cache_control.no_store
            assert viewer.get(team_media.removesuffix("/media"), headers=US).status_code == 503
            assert client.get(standalone, headers=US).status_code == 503
            assert client.get(child.headers["Location"], headers=US).status_code == 503
            assert client.get(watch, headers=US).status_code == 503
            assert client.post(prefix + "/social/facebook", headers=auth | {social_publication.MARKER: "1"},
                               json={}).status_code == 409
            found = json.loads((root / "manifest.json").read_text(encoding="utf-8"))["works"][0]
            connection = Mock(configured=False, owner="")
            connection.config.key = "facebook"
            connection.for_member.return_value = connection
            publisher = social_publication.FacebookPublisher(client.application, lambda: _tx(db), db, root,
                                                              connection, lambda _: found, None, None)
            with patch("facebook_upload.start") as external_upload:
                assert publisher.tick()
                external_upload.assert_not_called()
            with closing(sqlite3.connect(db)) as con:
                state, issue = con.execute("SELECT state,error FROM social_publication WHERE id=?", (social_job,)).fetchone()
                assert state == "failed" and "Protected videos" in issue

            (receipts / (uid + ".json")).write_text(json.dumps({
                "work": uid, "video": video_id, "provider": origin, "account": "acc1",
            }), encoding="utf-8")
            operator_page.get_by_role("button", name="Enable protection").click()
            expect(operator_page.get_by_role("status")).to_contain_text("Waiting for the old delivery to become private.")
            assert client.get(watch, headers=US).status_code == 404
            observed = []
            library_peer_handoff.process(lambda: _tx(db), receipts, origin, lambda _: _Peer(False, observed), lambda _: None)
            assert client.get(control, headers=auth).get_json()["state"] == "handoff"
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("UPDATE library_peer_handoff SET attempted=0 WHERE work=?", (uid,))
            library_peer_handoff.process(lambda: _tx(db), receipts, origin, lambda _: _Peer(True, observed), lambda _: None)
            assert ("set_public", video_id, False) in observed
            wait_state(lambda: client.get(control, headers=auth).get_json(), "ready")
            anonymous = client.application.test_client()
            assert anonymous.get(standalone + history_query, headers=US).status_code == 200
            assert anonymous.get(current_only, headers=US).status_code == 200
            assert anonymous.get(current_only + history_query, headers=US).status_code == 404
            with closing(sqlite3.connect(db)) as con:
                assert con.execute("SELECT COUNT(*) FROM library_protected_cut").fetchone() == (0,)
            team_context = stack.enter_context(browser.new_context(extra_http_headers=US))
            assert team_context.request.post(base + "/api/team/session", headers=TEAM, data={
                "email": "viewer@example.test", "password": "Source test viewer password",
            }).ok
            team_grant, team_license = render(team_context.new_page(), base + team_media.removesuffix("/media"))
            review_context = stack.enter_context(browser.new_context(extra_http_headers=US))
            for path in (standalone, folder_path):
                page = review_context.new_page()
                page.goto(base + path)
                expect(page.get_by_label("Review password")).to_be_visible()
                assert page.locator("#protectedPlayback").count() == 0
                page.get_by_label("Review password").fill(review_password)
                page.get_by_role("button", name="Open review").click()
                page.wait_for_url(base + path)
            standalone_grant, standalone_license = render(review_context.new_page(), base + standalone)
            child_grant, child_license = render(review_context.new_page(), base + child.headers["Location"])
            old_address = base + standalone + history_query
            preparing = review_context.request.get(old_address)
            assert preparing.status == 503 and preparing.headers["retry-after"] == "4"
            assert "Preparing protected playback for this review version." in preparing.text()

            def history_state():
                with closing(sqlite3.connect(db)) as con:
                    state = con.execute("SELECT state FROM library_protected_cut WHERE work=? AND cut=?",
                                        (uid, historical)).fetchone()
                return {"state": state[0] if state else None}

            wait_state(history_state, "ready")
            old_standalone, old_license = render(review_context.new_page(), old_address, historical=True)
            old_child, old_child_license = render(
                review_context.new_page(), base + child.headers["Location"] + history_query, historical=True,
            )
            assert old_license["kids"] == old_child_license["kids"] != standalone_license["kids"]
            assert old_standalone["manifest"].split("/")[-2] == old_child["manifest"].split("/")[-2]
            assert old_standalone["manifest"].split("/")[-2] != standalone_grant["manifest"].split("/")[-2]
            old_header = {protected.HEADER: old_standalone["grant"]}
            assert review_context.request.get(base + old_standalone["manifest"], headers=old_header | CA).status == 404
            assert review_context.request.get(base + old_child["manifest"], headers=old_header).status == 404
            assert review_context.request.get(base + standalone_grant["manifest"], headers=old_header).status == 404
            assert review_context.request.post(base + old_standalone["license"], headers=old_header,
                                               data=standalone_license).status == 404
            with closing(sqlite3.connect(db)) as con:
                stored = con.execute("SELECT source,state,LENGTH(kid),LENGTH(sealed) FROM library_protected_cut"
                                     " WHERE work=? AND cut=?", (uid, historical)).fetchone()
                assert stored == (prior_digest, "ready", 16, 44)
            assert all(review_context.request.get(base + path).status == 404 for path in review_media)
            assert team_context.request.get(base + team_media).status == 404
            review_header = {protected.HEADER: standalone_grant["grant"]}
            assert review_context.request.post(base + standalone_grant["license"], headers=review_header | CA,
                                               data=standalone_license).status == 404
            assert review_context.request.get(base + child_grant["manifest"], headers=review_header).status == 404
            assert client.get(standalone_grant["manifest"], headers=review_header | US).status_code == 404
            standalone_id = standalone.rsplit("/", 1)[1]
            with closing(sqlite3.connect(db)) as con, con:
                expiry = con.execute("SELECT expires FROM review_link WHERE id=?", (standalone_id,)).fetchone()[0]
                con.execute("UPDATE review_link SET expires=0 WHERE id=?", (standalone_id,))
            assert review_context.request.get(base + standalone_grant["manifest"], headers=review_header).status == 404
            assert review_context.request.get(base + old_standalone["manifest"], headers=old_header).status == 404
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("UPDATE review_link SET expires=? WHERE id=?", (expiry, standalone_id))
            assert client.delete(f"/api/team/members/{viewer_id}/works/{uid}", headers=auth, json={}).status_code == 204
            assert client.put(prefix + "/review-links/" + standalone_id, headers=auth,
                              json={"enabled": False}).status_code == 200
            assert client.put(f"/api/library/folders/{folder}/review-links/" + folder_path.rsplit("/", 1)[1],
                              headers=auth, json={"enabled": False}).status_code == 200
            for session, config, license_body in ((team_context, team_grant, team_license),
                                                  (review_context, standalone_grant, standalone_license),
                                                  (review_context, child_grant, child_license),
                                                  (review_context, old_standalone, old_license),
                                                  (review_context, old_child, old_child_license)):
                stale = {protected.HEADER: config["grant"]}
                for path in (config["manifest"], urljoin(config["manifest"], "chunk-stream0-00001.m4s")):
                    assert session.request.get(base + path, headers=stale).status == 404
                assert session.request.post(base + config["license"], headers=stale, data=license_body).status == 404
            context, config, license_message = view(browser, base, watch)
            stack.callback(context.close)
            headers = {protected.HEADER: config["grant"]}
            targets = [config["manifest"], urljoin(config["manifest"], "init-stream0.m4s"),
                       urljoin(config["manifest"], "chunk-stream0-00001.m4s")]
            for session in (context, team_context, review_context):
                for page in session.pages:
                    page.close()
            # Buffer the metered probes at the WSGI boundary so streaming
            # accounting completes before the test reads the exact byte total.
            metered = client.application.test_client()
            viewer_cookie = next(cookie for cookie in context.cookies(base) if cookie["name"] == protected.COOKIE)
            metered.set_cookie(protected.COOKIE, viewer_cookie["value"])

            def protected_bytes():
                response = client.post("/api/analytics/bandwidth-report", headers=auth, json={"videos": [uid]})
                assert response.status_code == 200
                return response.json["totals"]["vod_bytes"]

            before = protected_bytes()
            sent = 0
            for target in targets:
                authorized = metered.get(target, headers=headers | US, buffered=True)
                assert authorized.status_code == 200 and "no-store" in authorized.headers["cache-control"]
                sent += len(authorized.data)
                assert metered.head(target, headers=headers | US, buffered=True).status_code == 200
                assert metered.get(target, headers=headers | CA, buffered=True).status_code == 404
                assert client.get(target, headers=headers | US).status_code == 404
            assert context.request.post(base + config["license"], headers=headers | CA,
                                        data=license_message).status == 404
            assert client.post(config["license"], headers=headers | US, json=license_message).status_code == 404
            assert context.request.post(base + config["license"], headers=headers | US,
                                        data={"kids": ["wrong-id"], "type": "temporary"}).status == 404
            with patch("itsdangerous.timed.TimestampSigner.get_timestamp", return_value=int(time()) + protected.AGE + 1):
                assert context.request.post(base + config["license"], headers=headers | US,
                                            data=license_message).status == 404
            assert protected_bytes() - before == sent > 0

            with patch("protected_dash_media.package", side_effect=ValueError("Rehearsed failed rotation")):
                assert client.put(control, headers=auth, json={"action": "rotate"}).status_code == 200
                failed = wait_state(lambda: client.get(control, headers=auth).get_json(), "failed")
                assert failed["ready"]
            assert context.request.get(base + config["manifest"], headers=headers | US).ok
            assert client.put(control, headers=auth, json={"action": "rotate"}).status_code == 200
            wait_state(lambda: client.get(control, headers=auth).get_json(), "ready")
            assert history_state()["state"] is None
            assert context.request.post(base + config["license"], headers=headers | US,
                                        data=license_message).status == 404
            assert context.request.get(base + config["manifest"], headers=headers | US).status == 404
            assert all(client.get(path, headers=US).status_code == 404 for path in prior)
            assert all(client.get(path, headers=US).status_code == 404 for path in review_media)
            assert viewer.get(team_media, headers=US).status_code == 404

        with ExitStack() as stack:
            restarted, base = serve(stack)
            assert restarted.get(control, headers=auth).get_json()["ready"]
            second, active, current_license = view(browser, base, watch)
            stack.callback(second.close)
            active_headers = US | {protected.HEADER: active["grant"]}
            assert restarted.put(control, headers=auth, json={"action": "withdraw"}).status_code == 200
            assert second.request.post(base + active["license"], headers=active_headers, data=current_license).status == 404
            assert second.request.get(base + active["manifest"], headers=active_headers).status == 404
            assert restarted.get(watch, headers=US).status_code == 503
            assert all(restarted.get(path, headers=US).status_code == 404 for path in prior)
