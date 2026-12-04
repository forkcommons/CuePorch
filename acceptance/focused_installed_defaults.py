"""Check retained-source and statistics defaults plus approval persistence on installed Windows."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from playwright.sync_api import sync_playwright
import requests

from browser import chromium
from focused_installed_drive import digest, installed_workspace


def main(launcher, package, receipt):
    settings = {"CUEPORCH_PUBLIC_URL": ""}
    with TemporaryDirectory(prefix="cueporch-defaults-") as temporary:
        root = Path(temporary)
        master = root / "master.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "testsrc2=size=320x180:rate=24", "-t", "2", "-c:v", "libx264", str(master)], check=True)
        source_hash = digest(master)
        pending = {}
        with installed_workspace(root, launcher, settings) as (base, operator, home):
            objects = home / "collection" / "objects"
            manifest = home / "collection" / "manifest.json"
            auth = {"Authorization": f"Bearer {operator}"}

            def defaults(values):
                response = requests.put(base + "/api/library/upload-defaults", headers=auth, timeout=10,
                                        json={"upload_metadata": values})
                response.raise_for_status()
                assert response.json()["upload_metadata"] == values

            defaults({"keep_source": False, "hide_stats": True})
            upload_id = str(uuid4())

            def upload(identity, overrides):
                with master.open("rb") as stream:
                    return requests.post(base + "/api/library/uploads", headers=auth, timeout=30,
                                         data={"upload_id": identity, "upload_metadata": json.dumps(overrides)},
                                         files={"file": ("Master.mp4", stream, "video/mp4")})

            response = upload(upload_id, {})
            response.raise_for_status()
            first = response.json()["id"]
            item, = json.loads(manifest.read_text(encoding="utf-8"))["works"]
            assert item["id"] == first and item["source_upload_sha256"] == source_hash
            assert not (objects / source_hash).exists()
            assert [rendition["role"] for rendition in item["files"]] == ["playback"]
            assert upload(upload_id, {"keep_source": True}).json()["id"] == first
            assert not (objects / source_hash).exists()

            second = upload(str(uuid4()), {"keep_source": True, "hide_stats": False}).json()["id"]
            assert digest(objects / source_hash) == source_hash
            for item, hidden in ((first, True), (second, False)):
                details = requests.get(base + f"/api/library/work/{item}/details", headers=auth, timeout=5).json()
                assert details.get("hide_stats", False) is hidden
                changed = requests.put(base + f"/api/library/work/{item}/privacy", headers=auth, timeout=10,
                                       json={"visibility": "public", "embed": "anywhere"})
                changed.raise_for_status()
                likes = requests.get(base + f"/api/viewer/likes/work/{item}", timeout=10).json()
                assert (likes["likes"] is None) is hidden, likes
            with sync_playwright() as playwright, chromium(playwright) as browser:
                page = browser.new_page()
                page.goto(base + f"/watch/work/{first}")
                assert page.locator("video").evaluate(
                    "async v => { v.muted=true; await v.play(); return v.videoWidth; }") == 320

            policies = requests.get(base + "/api/policy", headers=auth, timeout=10).json()
            assert policies and not any(policies.values())
            for step in policies:
                r = requests.put(base + f"/api/policy/{step}", headers=auth, json={"required": True}, timeout=10)
                r.raise_for_status()
                action = str(uuid4())
                r = requests.put(base + f"/api/actions/{action}", headers=auth,
                                 json={"step": step, "payload": {}}, timeout=10)
                r.raise_for_status()
                assert r.json()["status"] == "waiting", (step, r.json())
                pending[step] = action

        with installed_workspace(root, launcher, settings) as (base, operator, _):
            auth = {"Authorization": f"Bearer {operator}"}
            saved = requests.get(base + "/api/policy", headers=auth, timeout=10).json()
            assert saved == dict.fromkeys(pending, True)
            for step, action in pending.items():
                url = base + f"/api/actions/{action}"
                assert requests.get(url, headers=auth, timeout=10).json()["status"] == "waiting"
                r = requests.put(base + f"/api/policy/{step}", headers=auth,
                                 json={"required": False}, timeout=10)
                r.raise_for_status()
                state = requests.get(url, headers=auth, timeout=10).json()
                assert (state["status"], state["decision"]) == ("eligible", "automatic")
    receipt.write_text(json.dumps(dict(
        execution=os.getenv("CUEPORCH_FOCUSED_EXECUTION", "signed-build-layout"),
        candidate="76dd1576ccb2a4eb427b766720e5c6d120c7ef13",
        installer_sha256=digest(package), launcher_sha256=digest(launcher),
        retention_defaults_and_retry=True, public_statistics_suppression=True,
        viewing_copy_decodes_width=320, approval_default_off_and_restart_switches=sorted(pending),
    ), indent=2) + "\n")


if __name__ == "__main__":
    main(*(Path(arg).resolve() for arg in sys.argv[1:]))
