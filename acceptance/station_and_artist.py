"""Exercise a package emitted by CivicCast and a direct artist submission on CuePorch."""

import argparse, json, os, secrets, sys, tempfile, threading, time
from contextlib import ExitStack
from pathlib import Path
import requests
from playwright.sync_api import sync_playwright
from browser import chromium
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from institution import create_app
from civiccast_destination import submit_package

p = argparse.ArgumentParser(description=__doc__)
p.add_argument("peer")
p.add_argument("media", type=Path)
p.add_argument("--station-package", type=Path, help="Use an existing package produced by CivicCast")
a = p.parse_args()
with tempfile.TemporaryDirectory() as temp, ExitStack() as cleanup:
    root = Path(temp)
    library = root / "collection"
    (library / "objects").mkdir(parents=True)
    (library / "manifest.json").write_text(
        json.dumps(dict(institution="Station", schema=1, works=[]))
    )
    os.environ["CUEPORCH_PEERTUBE_ORIGIN"] = a.peer
    station = secrets.token_hex(24)
    creator = secrets.token_hex(24)
    operator = secrets.token_hex(24)
    os.environ.update(CUEPORCH_STATION_KEY=station, CUEPORCH_CREATOR_KEY=creator)
    app = create_app(library, root / "state.sqlite", operator, "Station")
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            cleanup.callback(stop)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    auth = {"Authorization": "Bearer " + operator}
    gate = base + "/api/policy/intake"

    def package(label):
        from civiccast.cable.package import build_cable_file_package

        cap = root / "meeting.vtt"
        cap.write_text("WEBVTT\n\n00:00:00.000 --> 00:00:02.000\n" + label + "\n")
        return build_cable_file_package(
            asset_id="station-episode-27",
            title="Community episode",
            media_path=a.media,
            caption_path=cap,
            output_dir=root / "CivicCast",
            portal_url=None,
        ).zip_path

    def until(uid, status):
        for _ in range(180):
            jobs = requests.get(base + "/api/delivery", headers=auth, timeout=10).json()
            job = next(j for j in jobs if j["id"] == uid)
            if job["status"] == status:
                return job
            if job["status"] in ("failed", "superseded", "rejected"):
                raise RuntimeError(f"Delivery {job['status']}: {job['error']}")
            time.sleep(0.5)
        raise RuntimeError("Station delivery did not reach " + status)

    def require_intake(required):
        response = requests.put(gate, headers=auth, json={"required": required}, timeout=10)
        response.raise_for_status()
        assert response.json()["required"] is required

    def held(job_id, step="intake"):
        for _ in range(30):
            queued = requests.get(base + "/api/actions", headers=auth, timeout=10).json()
            if any(item["id"] == job_id + "-" + step and item["step"] == step for item in queued):
                assert until(job_id, "waiting")["remote"] is None
                return
            time.sleep(0.5)
        raise AssertionError(f"Delivery did not reach {step} approval.")

    try:
        zipfile = a.station_package or package("First caption")
        assert requests.get(base + "/api/policy", headers=auth, timeout=10).json()["intake"] is False
        for credential, endpoint in [(creator, "/api/station-packages"), (station, "/api/submissions")]:
            response = requests.post(base + endpoint, headers={"Authorization": "Bearer " + credential}, timeout=10)
            assert response.status_code == 403
        require_intake(True)
        caption_gate = base + "/api/policy/caption"
        requests.put(caption_gate, headers=auth, json={"required": True}, timeout=10).raise_for_status()
        item = submit_package(base, station, zipfile, True)
        held(item["job"])
        stable_embed = base + "/embed/work/" + item["work"]
        assert requests.get(stable_embed, allow_redirects=False, timeout=10).status_code == 404
        require_intake(False)
        held(item["job"], "caption")
        requests.put(caption_gate, headers=auth, json={"required": False}, timeout=10).raise_for_status()
        first = until(item["job"], "playable")
        repeated = submit_package(base, station, zipfile, True)
        assert repeated["job"] == item["job"]
        assert repeated["work"] == item["work"]
        second = until(repeated["job"], "playable")
        if not a.station_package:
            correction = submit_package(base, station, package("Corrected caption"), True)
            second = until(correction["job"], "playable")
            assert correction["work"] == item["work"] and correction["job"] != item["job"]
        assert second["remote"] == first["remote"]
        assert (
            requests.get(
                base + "/embed/work/" + item["work"], allow_redirects=False
            ).status_code
            == 302
        )
        for public in (False, True):
            reply = requests.post(
                base + "/api/delivery/" + item["work"],
                headers=auth,
                json={"public": public},
            )
            reply.raise_for_status()
            delivery = until(reply.json()["job"], "playable")
            assert delivery["remote"] == second["remote"]
            observed = requests.get(a.peer + "/api/v1/videos/" + delivery["remote"])
            assert observed.status_code == (200 if public else 401), (
                observed.status_code
            )
        require_intake(True)
        with sync_playwright() as pw:
            browser = chromium(pw)
            page = browser.new_page()
            page.goto(base + "/submit")
            page.locator("#access").fill(creator)
            page.locator("[name=title]").fill("Artist cut")
            page.locator("[name=credits]").fill("Fixture creator")
            page.locator("[name=master]").set_input_files(a.media)
            page.locator("[name=trailer]").set_input_files(a.media)
            page.locator("[name=public_trailer]").check()
            page.locator("[name=caption]").set_input_files(
                dict(
                    name="artist.vtt",
                    mimeType="text/vtt",
                    buffer=b"WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nArtist film caption.\n",
                )
            )
            with page.expect_response("**/api/submissions", timeout=120000) as response:
                page.get_by_role("button", name="Submit", exact=True).click()
            submitted = response.value.json()
            assert response.value.status == 201, submitted
            held(submitted["delivery"])
            held(submitted["trailer_delivery"])
            require_intake(False)
            private = until(submitted["delivery"], "playable")
            trailer = until(submitted["trailer_delivery"], "playable")
            assert len({private["remote"], trailer["remote"], second["remote"]}) == 3
            assert requests.get(a.peer + "/api/v1/videos/" + private["remote"], timeout=10).status_code == 401
            assert requests.get(a.peer + "/api/v1/videos/" + trailer["remote"], timeout=10).ok
            page.goto(stable_embed)
            prior_player = page.locator("video")
            prior_player.wait_for(state="attached", timeout=25000)
            station_width = prior_player.evaluate("async v => {v.muted=true; await v.play(); return v.videoWidth;}")
            assert station_width > 0
            browser.close()
        catalog = json.loads((library / "manifest.json").read_text())
        arts = next(w for w in catalog["works"] if w["title"] == "Artist cut")
        assert {f["role"] for f in arts["files"]} == {"original", "playback", "caption"}
        assert arts["source_privacy"] == "private" and len(catalog["works"]) == 3
        assert any(w.get("related_work") == arts["id"] for w in catalog["works"])
        derivative = next(f for f in arts["files"] if f["role"] == "playback")
        grant = requests.post(
            base + "/api/grants",
            headers=auth,
            json=dict(
                work=arts["id"],
                version=derivative["sha256"],
                origin="https://museum.example",
                starts=time.time() - 1,
                ends=time.time() + 900,
                agreement="Preview loan",
                audience="Members",
            ),
        )
        grant.raise_for_status()
        requests.delete(
            base + "/api/grants/" + grant.json()["id"], headers=auth
        ).raise_for_status()
        assert requests.get(a.peer + "/api/v1/videos/" + trailer["remote"]).ok
        assert "Artist cut (trailer)" in requests.get(base + "/").text
        assert requests.post(base + "/api/delivery/" + arts["id"], headers=auth,
                             json={"public": True}, timeout=10).status_code == 400
        current = requests.get(stable_embed, allow_redirects=False, timeout=10)
        destination = current.headers["Location"]
        sealed = requests.put(base + "/api/routes/work/" + item["work"], headers=auth, timeout=10,
                              json={"revision": "public-record", "destination": destination,
                                    "public_authorized": True, "public_record": True})
        sealed.raise_for_status()
        snapshot = (library / "manifest.json").read_bytes()
        denied = requests.post(base + "/api/delivery/" + item["work"], headers=auth,
                               json={"public": False}, timeout=10)
        assert denied.status_code == 400
        with zipfile.open("rb") as content:
            denied = requests.post(base + "/api/station-packages", data=content, timeout=10,
                                   params={"public": "false"},
                                   headers={"Authorization": "Bearer " + station, "Content-Type": "application/zip"})
        assert (library / "manifest.json").read_bytes() == snapshot, "A denied reimport changed the catalog."
        assert denied.status_code == 409, denied.text
        assert requests.get(stable_embed, allow_redirects=False, timeout=10).headers["Location"] == destination
        assert requests.get(a.peer + "/api/v1/videos/" + second["remote"], timeout=10).ok
        print(
            json.dumps(
                dict(
                    station_identity=item["work"],
                    repeat_preserved_remote=second["remote"],
                    upstream="CivicCast cable package builder",
                    approval_hold_released=True,
                    intake_gate_default_automatic=True,
                    intake_holds_station_and_creator_before_remote_creation=True,
                    station_caption_approval_independent_of_intake=True,
                    distinct_intake_credentials=True,
                    source_station_video_width=station_width,
                    public_record_reimport_denied_without_catalog_change=True,
                    private_then_public_again_same_video=True,
                    public_trailer_separate_from_private_master=True,
                    distinct_works=3,
                    private_artist_master_and_derivative=True,
                ),
                indent=2,
            )
        )
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
