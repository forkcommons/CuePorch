"""Check scoped publishing and original recovery with a real PeerTube destination."""

from contextlib import ExitStack
from hashlib import sha256
import json
import secrets
import shutil
import subprocess

import requests
from playwright.sync_api import sync_playwright

from browser import chromium
from cueporch import checksum
from installed_simulcast import free_port, wait_until
from installed_team_accounts import TEAM
from library_privacy import playback
from peertube_destination import PeerTube


def invite(client, base, auth, role):
    password = secrets.token_urlsafe(32)
    invitation = requests.post(base + "/api/team/invitations", headers=auth, timeout=10,
                               json={"email": f"{role}@example.test", "role": role})
    invitation.raise_for_status()
    joined = client.post(base + "/api/team/join", headers=TEAM, data={
        "invitation": invitation.json()["path"].split("#", 1)[1], "name": role.title(), "password": password,
    })
    assert joined.status == 201, joined.text()
    return joined.json()["id"]


def decode(page, address):
    assert page.goto(address).ok
    return page.locator("video").evaluate("""async v => {
        v.muted=true;
        await v.play();
        await new Promise(resolve => v.requestVideoFrameCallback(resolve));
        return v.videoWidth;
    }""")


def check_roles(base, origin, keys, publishing_account, publishing_password):
    auth = TEAM | {"Authorization": "Bearer " + keys["operator"]}

    def jobs():
        response = requests.get(base + "/api/delivery", headers=auth, timeout=10)
        response.raise_for_status()
        return response.json()

    completed = jobs()
    public = next(item for item in completed if item["want_public"] and item["status"] == "playable")
    private = next(item for item in completed if item["work"] != public["work"]
                   and not item["want_public"] and item["status"] == "playable")
    work = private["work"]
    hosted = origin + "/api/v1/videos/" + private["remote"]
    assert requests.get(hosted, timeout=10).status_code in (401, 403, 404)
    host = PeerTube(origin, publishing_account, publishing_password)
    with host.session:
        metadata = host.call("GET", "/api/v1/videos/" + private["remote"]).json()
        assert metadata["privacy"]["id"] == 3
        public_host_video = host.call("GET", "/api/v1/videos/" + public["remote"]).json()
        assert public_host_video["privacy"]["id"] == 1 and any(public_host_video["streamingPlaylists"])
        with sync_playwright() as playwright, chromium(playwright) as browser, ExitStack() as stack:
            contributor, viewer = [stack.enter_context(browser.new_context()) for _ in range(2)]
            invite(contributor.request, base, auth, "contributor")
            member = invite(viewer.request, base, auth, "viewer")
            video = base + f"/team/video/{work}"
            for context, role in ((contributor, "contributor"), (viewer, "viewer")):
                assert context.request.get(base + "/api/team/account").json()["role"] == role
                assert context.request.get(video + "/media").status == 404
                blocked = context.request.post(base + "/api/delivery/" + work, headers=TEAM,
                                               data={"public": True})
                assert blocked.status == 403
            grant = base + f"/api/team/members/{member}/works/{work}"
            requests.put(grant, headers=auth, json={"permission": "view"}, timeout=10).raise_for_status()
            assert decode(viewer.new_page(), video) == 320
            assert contributor.request.get(video + "/media").status == 404
            assert viewer.request.get(hosted).status in (401, 403, 404)
            requests.delete(grant, headers=auth, json={}, timeout=10).raise_for_status()
            assert viewer.request.get(video + "/media").status == 404
        assert host.call("GET", "/api/v1/videos/" + private["remote"]).json()["privacy"]["id"] == 3
    assert jobs() == completed
    return {"private_work": work, "original_export_work": public["work"],
            "authorized_operator_hosted_public_video": True,
            "contributor_and_viewer_cannot_publish": True, "view_grant_and_revocation": True,
            "host_private_video_remained_private": True}


def check_export(launcher, original, archive, original_keys, work, fixture, env):
    subprocess.run([str(launcher), "--data", str(original), "--export-archive", str(archive)],
                   check=True, timeout=45)
    exported = archive / "collection"
    hashes = json.loads((archive / "SHA256.json").read_text(encoding="utf8"))
    for name, digest in hashes.items():
        assert checksum(archive / name) == digest
    manifest = json.loads((exported / "manifest.json").read_text(encoding="utf8"))
    entry = next(item for item in manifest["works"] if item["id"] == work)
    master = next((item["sha256"] for item in entry["files"] if item["role"] == "original"), None)
    assert master, "The migrated source-quality work has no retained original."
    assert master == checksum(fixture) == hashes["collection/objects/" + master]
    rights = json.loads((archive / "rights-and-routes.json").read_text(encoding="utf8"))
    assert all("password_hash" not in member for member in rights["team_member"])
    assert not {"team_session", "team_invitation"}.intersection(rights)
    assert "operator.json" not in {name.rsplit("/", 1)[-1] for name in hashes}

    restored = original.with_name("portable-recovered")
    # Use fresh workspace credentials and reapply a view grant. The portable
    # export deliberately does not carry the original workspace's credentials.
    keys = {"institution": original_keys["institution"]}
    keys.update({kind: secrets.token_urlsafe(32) for kind in ("operator", "creator", "station", "publisher")})
    shutil.copytree(exported, restored / "collection")
    (restored / "operator.json").write_text(json.dumps(keys), encoding="utf8")
    offline = {key: value for key, value in env.items()
               if key not in {"CUEPORCH_PEERTUBE_ORIGIN", "CUEPORCH_SIMULATOR", "PEERTUBE_USERNAME", "PEERTUBE_PASSWORD"}}
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    proof = restored / "desktop-session.json"
    with subprocess.Popen([str(launcher), "--data", str(restored), "--headless"],
                          env=offline | {"CUEPORCH_DESKTOP_PORT": str(port)}) as process:
        try:
            wait_until(lambda: proof.exists(), 25, "Restored native workspace did not start.")
            url = json.loads(proof.read_text(encoding="utf8"))["url"]
            shell = {"Authorization": "Bearer " + url.split("#", 1)[1]}
            status = requests.get(base + "/desktop/api/status", headers=shell, timeout=10)
            status.raise_for_status()
            assert status.json()["origin"] is None
            auth = TEAM | {"Authorization": "Bearer " + keys["operator"]}
            work_url = base + "/api/library/work/" + work
            candidates = requests.get(work_url, headers=auth, timeout=10)
            candidates.raise_for_status()
            assert any(item["sha256"] == master for item in candidates.json()["files"])
            with sync_playwright() as playwright, chromium(playwright) as browser:
                viewer = browser.new_context()
                video = base + f"/team/video/{work}"
                assert viewer.request.get(video + "/media").status == 401
                member = invite(viewer.request, base, auth, "viewer")
                requests.put(base + f"/api/team/members/{member}/works/{work}", headers=auth,
                             json={"permission": "view"}, timeout=10).raise_for_status()
                assert decode(viewer.new_page(), video) == 320
                restored_media = viewer.request.get(video + "/media")
                assert restored_media.ok
                playback_hash = playback(entry)["sha256"]
                assert sha256(restored_media.body()).hexdigest() == playback_hash
            requests.post(base + "/desktop/api/quit", headers=shell, timeout=10).raise_for_status()
            assert process.wait(timeout=20) == 0
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)
    return {"archive_hash_count": len(hashes), "recovered_original_sha256": master,
            "recovered_original_bytes": (exported / "objects" / master).stat().st_size,
            "recovered_playback_sha256": playback_hash, "recovered_playback_width": 320,
            "restored_without_host_or_old_session": True}
