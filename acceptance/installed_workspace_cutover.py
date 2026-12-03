"""Transfer the same controlled source account into two installed workspaces."""

import csv
import hashlib
import json
from time import monotonic
from urllib.parse import urljoin

from playwright.sync_api import expect
import requests


def map_video(page, source_id):
    with page.expect_download() as download:
        page.get_by_role("button", name="Download embed map").click()
    with download.value.path().open(encoding="utf-8", newline="") as stream:
        return next(row for row in csv.DictReader(stream) if row["source_id"] == source_id)


def check_workspace_cutover(browser, station, arts, arts_home, source, museum, venue):
    station_url, station_auth = station
    arts_url, arts_auth = arts
    started = monotonic()
    original_embed = museum.embed
    legacy = source + "/fixture/legacy-player"
    station_inventory = requests.get(station_url + "/api/library", headers=station_auth, timeout=10)
    station_inventory.raise_for_status()
    station_id = next(row["id"] for row in station_inventory.json() if row["title"] == "Station meeting")
    station_embed = station_url + "/embed/work/" + station_id

    def play(page, embed):
        museum.embed = embed
        page.goto(venue)
        video = page.frame_locator("iframe").locator("video")
        width = video.evaluate("async v => {v.muted=true; await v.play(); return v.videoWidth;}")
        assert width == 320 and page.frames[1].url == embed
        return width

    try:
        with browser.new_context() as guest, browser.new_context() as staff:
            viewer = guest.new_page()
            play(viewer, legacy)
            station_width = play(viewer, station_embed)
            operator = staff.new_page()
            operator.goto(arts_url + "/operator/migration")
            operator.get_by_label("Operator credential").fill(arts_auth["Authorization"].removeprefix("Bearer "))
            operator.get_by_role("button", name="Preview transfer").click()
            expect(operator.locator("#status")).to_have_text("inventoried", timeout=30_000)
            empty = requests.get(arts_url + "/api/library", headers=arts_auth, timeout=10)
            empty.raise_for_status()
            assert empty.json() == []
            operator.get_by_role("button", name="Transfer privately").click()
            expect(operator.locator("#status")).to_have_text("transferred", timeout=30_000)

            manifest = json.loads((arts_home / "collection" / "manifest.json").read_text(encoding="utf-8"))
            works = {str(row["source_id"]): row for row in manifest["works"]}
            assert set(works) == {"71", "72", "73"}
            arts_id = works["71"]["id"]
            assert arts_id != station_id
            for source_id, role in (("71", "original"), ("72", "playback")):
                asset, = (item for item in works[source_id]["files"] if item["role"] == role)
                response = requests.get(f"{source}/media/{source_id}.mp4", timeout=10)
                response.raise_for_status()
                with (arts_home / "collection" / "objects" / asset["sha256"]).open("rb") as retained:
                    assert hashlib.file_digest(retained, "sha256").hexdigest() == hashlib.sha256(response.content).hexdigest()
            assert requests.get(arts_url + "/api/migration/resources.csv", headers=station_auth, timeout=10).status_code == 403
            assert requests.get(station_url + "/watch/work/" + arts_id, timeout=10).status_code == 404
            private_map = map_video(operator, "71")
            assert not private_map["embed_url"] and not private_map["watch_url"]

            operator.get_by_label("Restore public listing for Station meeting").check()
            operator.get_by_role("button", name="Restore selected public listings").click()
            expect(operator.locator("#migrationCatalogStatus")).to_contain_text("1 public")
            published = map_video(operator, "71")
            assert published["old_url"] == private_map["old_url"]
            arts_embed = urljoin(arts_url, published["embed_url"])
            arts_width = play(viewer, arts_embed)

            rollback = monotonic()
            operator.get_by_label("Undo public listing for Station meeting").check()
            operator.get_by_role("button", name="Undo selected listings").click()
            expect(operator.locator("#migrationCatalogStatus")).to_contain_text("1 now private")
            assert requests.get(arts_embed, headers={"Sec-Fetch-Dest": "iframe"}, timeout=10).status_code == 404
            assert requests.get(arts_url + "/watch/work/" + arts_id, timeout=10).status_code == 404
            retained = arts_home / "collection" / "objects" / next(
                item["sha256"] for item in works["71"]["files"] if item["role"] == "original")
            assert retained.is_file()
            play(viewer, legacy)
            play(viewer, station_embed)
            return dict(same_source_independent_inventory=True, preview_does_not_import=True,
                        original_and_playback_hashes_matched=True, no_cross_workspace_credentials=True,
                        both_embeds_decoded=[station_width, arts_width], arts_rollback_revokes_embed=True,
                        arts_rollback_preserves_media=True, legacy_and_station_play_after_arts_rollback=True,
                        elapsed_seconds=round(monotonic() - started, 3), rollback_seconds=round(monotonic() - rollback, 3))
    finally:
        museum.embed = original_embed
