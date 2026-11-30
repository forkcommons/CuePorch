"""Exercise protected watch delivery over real HTTP with temporary EME licenses."""

from contextlib import ExitStack, closing
from io import BytesIO
import json
import re
import secrets
import sqlite3
from threading import Event
from time import monotonic, sleep, time
from unittest.mock import patch
from urllib.parse import urljoin

from PIL import Image
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from test_protected_dash_media import build_fixture
from test_vod_region_handoff import _Peer, _tx
import library_peer_handoff
import library_protected_media as protected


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
    operator = secrets.token_urlsafe(32)
    auth = TEAM | {"Authorization": "Bearer " + operator}
    origin = "https://peer.example"
    receipts = tmp_path / "receipts"
    receipts.mkdir()

    def serve(stack):
        app = create_app(root, db, operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        return app.test_client(), f"http://127.0.0.1:{server.server_port}"

    def view(browser, base, watch):
        context = browser.new_context(extra_http_headers=US)
        page = context.new_page()
        with page.expect_response(lambda response: response.url.endswith("/license") and response.status == 200) as license_reply:
            page.goto(base + watch)
            page.locator("video").evaluate("""video => {
                window.rendered = 0;
                function frame() { window.rendered++; video.requestVideoFrameCallback(frame); }
                video.requestVideoFrameCallback(frame);
                video.play().catch(() => {});
            }""")
        page.wait_for_function("window.rendered >= 4", timeout=15000)
        with Image.open(BytesIO(page.locator("video").screenshot())) as pixels:
            red, green, blue = pixels.convert("RGB").getpixel((pixels.width // 2, pixels.height // 2))
        assert red > 170 and green < 65 and 30 <= blue <= 95
        config = json.loads(page.locator("#protectedPlayback").text_content())
        assert not page.locator("video").get_attribute("src").startswith("/shared-video")
        assert "no-store" in license_reply.value.headers["cache-control"]
        return context, config, license_reply.value.request.post_data_json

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

            job, video_id = secrets.token_hex(16), "hosted-fixture"
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("""INSERT INTO publication_job(id,work,revision,want_public,scheduled,status,remote,error,kind)
                    VALUES(?,?,?,1,0,'playable',?,NULL,'work')""", (job, uid, secrets.token_hex(16), video_id))
                con.execute("INSERT INTO route VALUES(?,?,?,?,?,?)",
                            ("work", uid, origin + "/videos/embed/" + video_id, "Fixture", 0, job))
            (receipts / (uid + ".json")).write_text(json.dumps({
                "work": uid, "video": video_id, "provider": origin, "account": "acc1",
            }), encoding="utf-8")
            operator_page = browser.new_page()
            operator_page.goto(base + "/operator/videos/" + uid + "/protected-playback")
            operator_page.get_by_label("Installation credential").fill(operator)
            operator_page.get_by_role("button", name="Open protected playback").click()
            operator_page.get_by_role("button", name="Enable protection").click()
            expect(operator_page.get_by_role("status")).to_contain_text("Waiting for the old delivery to become private.")
            assert all(client.get(path, headers=US).status_code == 404 for path in prior)
            assert client.get(watch, headers=US).status_code == 404

            observed = []
            library_peer_handoff.process(lambda: _tx(db), receipts, origin, lambda _: _Peer(True, observed), lambda _: None)
            assert ("set_public", video_id, False) in observed
            wait_state(lambda: client.get(control, headers=auth).get_json(), "ready")
            context, config, license_message = view(browser, base, watch)
            stack.callback(context.close)
            headers = {protected.HEADER: config["grant"]}
            targets = [config["manifest"], urljoin(config["manifest"], "init-stream0.m4s"),
                       urljoin(config["manifest"], "chunk-stream0-00001.m4s")]
            for target in targets:
                authorized = context.request.get(base + target, headers=headers | US)
                assert authorized.ok and "no-store" in authorized.headers["cache-control"]
                assert context.request.get(base + target, headers=headers | CA).status == 404
                assert client.get(target, headers=headers | US).status_code == 404
            assert context.request.post(base + config["license"], headers=headers | CA,
                                        data=license_message).status == 404
            assert client.post(config["license"], headers=headers | US, json=license_message).status_code == 404
            assert context.request.post(base + config["license"], headers=headers | US,
                                        data={"kids": ["wrong-id"], "type": "temporary"}).status == 404
            with patch("itsdangerous.timed.TimestampSigner.get_timestamp", return_value=int(time()) + protected.AGE + 1):
                assert context.request.post(base + config["license"], headers=headers | US,
                                            data=license_message).status == 404

            with patch("protected_dash_media.package", side_effect=ValueError("Rehearsed failed rotation")):
                assert client.put(control, headers=auth, json={"action": "rotate"}).status_code == 200
                failed = wait_state(lambda: client.get(control, headers=auth).get_json(), "failed")
                assert failed["ready"]
            assert context.request.get(base + config["manifest"], headers=headers | US).ok
            assert client.put(control, headers=auth, json={"action": "rotate"}).status_code == 200
            wait_state(lambda: client.get(control, headers=auth).get_json(), "ready")
            assert context.request.post(base + config["license"], headers=headers | US,
                                        data=license_message).status == 404
            assert context.request.get(base + config["manifest"], headers=headers | US).status == 404
            assert all(client.get(path, headers=US).status_code == 404 for path in prior)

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
