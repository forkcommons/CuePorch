"""Verify operator capacity against this installation's own data and roles."""

from contextlib import ExitStack
import secrets
import shutil
import subprocess
from time import monotonic, sleep

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import checksum, dump, work_id
from institution import create_app
import local_model
from test_drive_import import QuietHandler, service_worker


def test_workspace_capacity_and_member_access(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setenv("CUEPORCH_MAX_UPLOAD_BYTES", str(2 * 1024**3))
    monkeypatch.setenv("CUEPORCH_OLLAMA_MODEL", "capacity-fixture")
    monkeypatch.setattr(local_model, "generate",
                        lambda prompt, schema, stopping=None: {"script": "Welcome to our studio."})
    root = tmp_path / "collection"
    objects = root / "objects"
    objects.mkdir(parents=True)
    manifest = dict(schema=1, institution="station", works=[])
    dump(root / "manifest.json", manifest)
    raw_credential = secrets.token_urlsafe(32)
    app = create_app(root, tmp_path / "workspace.sqlite", raw_credential, "station")
    raw = {"Authorization": "Bearer " + raw_credential, "X-CuePorch-Team": "1"}
    marker = {"Authorization": "Bearer team-session", "X-CuePorch-Team": "1"}
    client = app.test_client()

    def invite(email, role):
        response = client.post("/api/team/invitations", headers=raw, json=dict(email=email, role=role))
        assert response.status_code == 201, response.get_data(as_text=True)
        return response.json["path"].split("#", 1)[1]

    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        origin = f"http://127.0.0.1:{server.server_port}"
        account_api = origin + "/api/workspace/capacity"
        storage_api = origin + "/api/library/storage"

        def join(page, name, role):
            invitation = invite(f"{name.lower()}@fixture.example", role)
            result = page.request.post(origin + "/api/team/join", headers=marker,
                                       data=dict(invitation=invitation, name=name, password="Local capacity fixture"))
            assert result.status == 201, result.text()
            return result.json()["id"]

        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            operator = browser.new_page()
            assert operator.request.get(account_api).status == 403
            operator.goto(origin + "/operator")
            operator.get_by_label("Operator credential").fill(raw_credential)
            operator.get_by_role("button", name="Open workspace overview").click()
            expect(operator.locator("#homeStorageStatus")).to_contain_text("Archive: empty (0 B).")
            expect(operator.locator("#homeUploadCapacity")).to_contain_text("2 GiB per file")
            expect(operator.locator("#homeTeamCapacity")).to_have_text("0 active team accounts.")
            expect(operator.locator("#homeBandwidthCapacity")).to_have_text("0 B served · Live 0 B · On demand 0 B")
            expect(operator.locator("#homeAICapacity")).to_have_text("0 completed results. No workspace limit.")
            empty = operator.request.get(account_api, headers=raw)
            assert empty.ok and "no-store" in empty.headers["cache-control"]
            assert empty.json()["storage"]["host_volume_total_bytes"] == shutil.disk_usage(objects).total
            assert operator.request.get(account_api, headers=raw | {"Origin": "https://foreign.example"}).status == 403

            owner, admin, viewer, creator, removed = (browser.new_page() for _ in range(5))
            owner_id = join(owner, "Owner", "admin")
            join(admin, "Administrator", "admin")
            join(viewer, "Viewer", "viewer")
            creator_id = join(creator, "Creator", "viewer")
            removed_id = join(removed, "Former", "contributor")
            invite("pending@fixture.example", "admin")
            assert client.put(f"/api/team/owner/{owner_id}", headers=raw, json={"previous": None}).status_code == 204
            assert client.post("/api/team/groups", headers=raw, json=dict(
                name="Production", members=[creator_id], folders=[], default_role="contributor_plus"
            )).status_code == 201
            assert client.delete(f"/api/team/members/{removed_id}", headers=raw, json={}).status_code == 204
            assert removed.request.get(account_api, headers=marker).status == 403

            clip = tmp_path / "archive.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=128x72",
                            "-t", "0.5", "-pix_fmt", "yuv420p", str(clip)], check=True)
            digest, size = checksum(clip), clip.stat().st_size
            clip.replace(objects / digest)
            uid = work_id("station", "cueporch-upload", "capacity-fixture")
            manifest["works"] = [dict(id=uid, provider="cueporch-upload", source_id="capacity-fixture",
                                      title="Private archive video", source_url="", disposition="playback copy only", files=[dict(
                                          role="playback", format="mp4", sha256=digest, bytes=size
                                      )])]
            dump(root / "manifest.json", manifest)
            media = owner.request.get(f"{origin}/team/video/{uid}/media", headers={"Range": "bytes=0-11"})
            assert media.status == 206 and len(media.body()) == 12

            ai_url = origin + "/api/team/ai"
            settings = owner.request.get(ai_url, headers=marker).json()
            settings["settings"]["result_limit"] = 4
            assert owner.request.put(ai_url, headers=marker, data=settings).ok
            job = owner.request.post(origin + "/api/studio/scripts", headers=marker,
                                     data=dict(brief="Welcome the audience.", template="", tone="Direct",
                                               length="Short", mode="fresh"))
            assert job.ok, job.text()
            deadline = monotonic() + 12
            while monotonic() < deadline:
                response = owner.request.get(account_api, headers=marker)
                assert response.ok, response.text()
                result = response.json()
                if result["ai"]["completed"]:
                    break
                sleep(0.1)
            assert result["ai"] == {"completed": 1, "limit": 4}
            assert result["storage"]["archive_objects"] == 1
            assert result["storage"]["archive_object_bytes"] == size
            assert result["storage"]["host_volume_used_bytes"] > size
            assert result["team"] == dict(active=4, roles=dict(owner=1, admin=1, contributor_plus=1,
                                                             contributor=0, viewer=1))
            assert result["bandwidth"] == dict(live_bytes=0, vod_bytes=12, total_bytes=12)
            assert "Private archive video" not in response.text()

            owner.goto(origin + "/team")
            expect(owner.locator("#teamIdentity")).to_have_text("Owner · Owner")
            owner.get_by_role("link", name="Review workspace capacity").click()
            expect(owner.locator("#homeTeamCapacity")).to_have_text("4 active team accounts.")
            expect(owner.locator("#homeStorageStatus")).to_contain_text("Archive: 1 object")
            expect(owner.locator("#homeBandwidthCapacity")).to_have_text("12 B served · Live 0 B · On demand 12 B")
            expect(owner.locator("#homeAICapacity")).to_have_text("1 of 4 results used. 3 available.")
            owner.get_by_role("link", name="Open bandwidth report").click()
            expect(owner.get_by_label("Report type")).to_have_value("bandwidth")
            expect(owner.locator("#bandwidthReport")).to_be_visible()

            for page, entitlement in ((admin, "Manage the workspace Library and team"),
                                      (viewer, "View videos shared with your account."),
                                      (creator, "use advanced tools on videos you can edit.")):
                page.goto(origin + "/team")
                expect(page.locator("#teamEntitlement")).to_contain_text(entitlement)
                expect(page.get_by_role("link", name="Review workspace capacity")).to_be_hidden()
                for target in (account_api, storage_api, ai_url):
                    assert page.request.get(target, headers=marker).status == 403
            assert viewer.request.post(origin + "/api/analytics/bandwidth-report", headers=marker, data={}).status == 403
            admin.goto(origin + "/operator")
            expect(admin.locator("#workspaceHomeData")).to_be_visible()
            expect(admin.locator("#homeCapacity")).to_be_hidden()
            expect(admin.locator("#homeTeamCapacity")).to_be_empty()
