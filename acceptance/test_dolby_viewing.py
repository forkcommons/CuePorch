"""Acceptance for viewer-safe Dolby Vision Profile 8.1."""

from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
import re
import secrets

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from catalog import video_version_key
from hdr_fixture import ffmpeg
from institution import create_app
from media_tools import run_media
from test_drive_import import QuietHandler, service_worker


SOURCE = Path(__file__).parent / "fixtures" / "dolby" / "profile-8-1.mp4"


def inspect(path):
    probe = run_media(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-show_frames",
                       "-of", "json", str(path)], timeout=15)
    assert probe.returncode == 0, probe.stderr
    return json.loads(probe.stdout)


def test_dolby_vision_viewing_copy_and_revocation(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "library"
    (root / "objects").mkdir(parents=True)
    manifest = root / "manifest.json"
    manifest.write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    original = SOURCE.read_bytes()
    source_info = inspect(SOURCE)
    assert b"private-marker" in original and b"x265" in original
    assert len(source_info["streams"]) == 3

    with ExitStack() as stack:
        app = create_app(root, tmp_path / "workspace.sqlite", operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        client = app.test_client()
        with SOURCE.open("rb") as stream:
            uploaded = client.post("/api/library/uploads", headers=auth, data={
                "file": (stream, SOURCE.name), "upload_id": secrets.token_hex(16),
            })
        assert uploaded.status_code == 201, uploaded.text
        uid = uploaded.json["id"]
        prefix, watch, embed = f"/api/library/work/{uid}", f"/watch/work/{uid}", f"/embed/work/{uid}"
        privacy = {"visibility": "public", "embed": "anywhere", "download": False}
        assert client.put(prefix + "/privacy", headers=auth, json=privacy).status_code == 200
        details = client.get(prefix + "/details", headers=auth).json
        details["license"] = "by"
        assert client.put(prefix + "/details", headers=auth, json=details).status_code == 200
        page = client.get(watch).text
        dolby_url = re.search(r'data-archive-dolby="([^"]+)"', page)[1]
        hdr_url = re.search(r'data-archive-hdr="([^"]+)"', page)[1]
        sdr_url = re.search(r'src="(/shared-video/[^"]+)"', page)[1]
        assert "data-archive-dolby=" in client.get(embed, headers={"Sec-Fetch-Dest": "iframe"}).text
        assert client.get(sdr_url + "?download=1").status_code == 403
        assert client.get(dolby_url + "?download=1").status_code == 403
        assert client.get(f"/objects/{sha256(original).hexdigest()}").status_code == 404

        response = client.get(dolby_url)
        assert response.status_code == 200 and response.mimetype == "video/mp4"
        assert "no-store" in response.headers["Cache-Control"]
        assert response.data != original and b"private-marker" not in response.data and b"x265" not in response.data
        partial = client.get(dolby_url, headers={"Range": "bytes=0-255"})
        assert partial.status_code == 206 and partial.data == response.data[:256]

        target = tmp_path / "viewing.mp4"
        target.write_bytes(response.data)
        info = inspect(target)
        video, audio = info["streams"]
        assert (video["codec_tag_string"], video["pix_fmt"], video["color_transfer"]) == (
            "dvh1", "yuv420p10le", "smpte2084"
        )
        assert audio["codec_name"] == "aac"
        config, = [item for item in video["side_data_list"] if item["side_data_type"] == "DOVI configuration record"]
        assert (config["dv_profile"], config["dv_bl_signal_compatibility_id"], config["el_present_flag"]) == (8, 1, 0)
        frames = [frame for frame in info["frames"] if frame["media_type"] == "video"]
        assert len(frames) == 24
        for frame in frames:
            side_data = {item["side_data_type"] for item in frame["side_data_list"]}
            assert "Dolby Vision RPU Data" in side_data
            assert "Dolby Vision Metadata" in side_data
            assert not any("Unregistered" in item for item in side_data)
        for filename in (SOURCE, target):
            hashes = ffmpeg("-v", "error", "-i", filename, "-map", "0:V:0", "-f", "framemd5", "-").stdout
            if filename == SOURCE:
                picture = [row for row in hashes.splitlines() if not row.startswith(b"#")]
            else:
                assert len(picture) == len(frames)
                assert [row.split(b",")[-1] for row in hashes.splitlines() if not row.startswith(b"#")] == [
                    row.split(b",")[-1] for row in picture
                ]

        work = json.loads(manifest.read_text(encoding="utf-8"))["works"][0]
        assert {item["role"] for item in work["files"]} >= {"original", "hdr_playback", "dolby_vision_playback"}
        original_object = next(item["sha256"] for item in work["files"] if item["role"] == "original")
        assert (root / "objects" / original_object).read_bytes() == original
        version = video_version_key(work)
        assert client.post(prefix + "/versions/prepare-hdr", headers=auth, json={"current": version}).status_code == 200

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        stack.enter_context(service_worker(server))
        base = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as pw, chromium(pw) as browser:
            viewer = browser.new_page()
            assert viewer.goto(base + watch).ok
            quality = viewer.get_by_label("Playback quality")
            expect(quality).to_have_value("sdr")
            viewer.route(re.compile("/shared-hdr/.*"), lambda route: route.abort()
                         if route.request.resource_type == "media" else route.continue_())
            quality.select_option("dolby")
            expect(viewer.locator("[data-archive-dolby] [role=status]")).to_contain_text(
                "Returning to standard playback."
            )
            expect(quality).to_have_value("sdr")
            expect(viewer.locator("video")).to_have_attribute("src", re.compile("/shared-video/"))
            expect(quality.locator("option[value=hdr]")).to_have_count(1)
            assert client.get(hdr_url).status_code == 200

        assert client.put(prefix + "/privacy", headers=auth, json={"visibility": "private", "embed": "disabled"}).status_code == 200
        assert client.get(dolby_url, headers={"Range": "bytes=0-255"}).status_code == 404
        assert client.put(prefix + "/privacy", headers=auth, json=privacy).status_code == 200
        refreshed_url = re.search(r'data-archive-dolby="([^"]+)"', client.get(watch).text)[1]
        enabled = client.put(prefix + "/protected-playback", headers=auth, json={"action": "enable"})
        assert enabled.status_code in (200, 202), enabled.text
        assert client.get(refreshed_url).status_code == 404
        assert "data-archive-dolby" not in client.get(watch).text
