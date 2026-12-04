"""Installed keyboard tour checks using the same device, review and studio controls as source."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
import requests

from browser import chromium
from focused_installed_drive import digest, exercise
from test_workspace_activity import check_tour


def run(base, operator, clip, _contract):
    auth = {"Authorization": f"Bearer {operator}"}
    with clip.open("rb") as media:
        uploaded = requests.post(base + "/api/library/uploads", headers=auth, timeout=30,
                                 data={"upload_id": str(uuid4())}, files={"file": ("Tour clip.mp4", media, "video/mp4")})
    uploaded.raise_for_status()
    work = uploaded.json()["id"]
    password = "Synthetic password for this review"
    review = requests.post(base + f"/api/library/work/{work}/review-links", headers=auth, timeout=10,
                           json={"name": "Preview tour", "password": password, "allow_comment": True})
    review.raise_for_status()
    now = datetime.now(timezone.utc)
    schedule = {field: (now + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M")
                for field, offset in (("start", -1), ("end", 20))}
    created = requests.post(base + "/api/live-events", headers=auth, timeout=10, json={
        "title": "Studio tour", "visibility": "private", "type": "live", "latency": "standard", "save_replay": False,
        "schedule": schedule | {"timezone": "UTC", "repeat": "none"},
    })
    created.raise_for_status()
    event = created.json()
    occurrence, = event["occurrences"]
    with sync_playwright() as playwright, chromium(playwright) as browser:
        manager = browser.new_context()
        manager.add_init_script("sessionStorage.setItem('cueporchOperator', %s)" % json.dumps(operator))
        page = manager.new_page()
        page.goto(base + f"/operator/videos/{work}")
        check_tour(page, [
            ("#previewTitle", "Preview the video"), ("#videoMetaTitle", "Describe the video"),
            ("#videoReviewLinks", "Share for review"),
        ])
        page.goto(f"{base}/operator/live-events/{event['id']}/{occurrence['id']}/studio")
        check_tour(page, [
            ("#recordSources", "Connect your sources"), ("#studioScenes", "Prepare scenes and graphics"),
            ("#recordProductionMode", "Choose a production mode"),
        ])
        assert page.locator("#browserProductionMode").input_value() == "broadcast"
        guest = browser.new_context(viewport={"width": 390, "height": 780}).new_page()
        guest.goto(base + review.json()["path"])
        expect(guest.get_by_role("button", name="Take a tour")).to_have_count(0)
        guest.get_by_label("Review password").fill(password)
        guest.get_by_role("button", name="Open review").click()
        check_tour(guest, [
            ("#reviewTourPlayer", "Play the selected version"), ("#reviewPlayerControls", "Inspect a moment"),
            ("#reviewTourFeedback", "Find feedback"),
        ])
        width = guest.locator("video").evaluate("async v => {v.muted = true; await v.play(); return v.videoWidth}")
        assert width == 320
    return dict(video_details_tour=True, live_studio_tour=True, protected_mobile_review_tour=True,
                keyboard_open_back_escape_focus_finish=True, review_playback_width=width)


def main(launcher, package, report):
    with TemporaryDirectory(prefix="cueporch-tour-") as scratch:
        root = Path(scratch)
        clip = root / "tour.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "testsrc2=size=320x180:rate=24", "-t", "2", "-c:v", "libx264", str(clip)], check=True)
        # No fixture proxy is needed. The test passes only loopback app requests.
        result = exercise(root, launcher, 1, "", clip, None, check=run)
    report.write_text(json.dumps(dict(result,
        execution=os.getenv("CUEPORCH_FOCUSED_EXECUTION", "signed-build-layout"),
        candidate="76dd1576ccb2a4eb427b766720e5c6d120c7ef13",
        installer_sha256=digest(package), launcher_sha256=digest(launcher)), indent=2) + "\n")


if __name__ == "__main__":
    main(*(Path(arg).resolve() for arg in sys.argv[1:]))
