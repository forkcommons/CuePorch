"""Run the existing WooCommerce browser journey using the installed app and its plugin."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlparse
from uuid import uuid4

from playwright.sync_api import sync_playwright
import requests

from browser import chromium
from installed_simulcast import free_port
from test_woocommerce_playback import verify_storefront


def digest(item):
    with item.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(base, operator, clip):
    shop = os.environ["CUEPORCH_WOO_STOREFRONT"]
    product_id = int(os.environ["CUEPORCH_WOO_PRODUCT_ID"])
    assert os.environ["CUEPORCH_WOO_DISPOSABLE"] == "1" and urlparse(shop).hostname == "127.0.0.1"
    auth = {"Authorization": f"Bearer {operator}"}
    posted = requests.post(base + "/api/library/uploads", headers=auth, timeout=30,
                           data={"upload_id": str(uuid4())}, files={"file": (clip.name, clip.read_bytes(), "video/mp4")})
    posted.raise_for_status()
    uid = posted.json()["id"]
    requests.put(base + f"/api/library/work/{uid}/privacy", headers=auth, timeout=10, json={
        "visibility": "public", "embed": "domains", "domains": [urlparse(shop).netloc], "download": False,
    }).raise_for_status()
    with sync_playwright() as playwright, chromium(playwright) as browser:
        verify_storefront(browser, shop, product_id, base, operator, uid, clip)


def main(package, report):
    launcher = Path("/opt/cueporch/CuePorch")
    plugin = launcher.parent / "integrations/wordpress/cueporch-video"
    assert plugin.resolve() == Path("storefront-fixture/integrations/wordpress/cueporch-video").resolve()
    with TemporaryDirectory(prefix="cueporch-store-") as scratch:
        root = Path(scratch)
        home, clip = root / "profile", root / "Embed clip.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "testsrc2=size=320x180:rate=24", "-t", "5", "-c:v", "libx264",
                        "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(clip)], check=True)
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        env = dict(os.environ, CUEPORCH_PUBLIC_URL=base, CUEPORCH_DESKTOP_PORT=str(port))
        with subprocess.Popen([str(launcher), "--headless", "--data", str(home)], env=env) as process:
            authorization = None
            try:
                marker = home / "desktop-session.json"
                deadline = time.monotonic() + 40
                while not marker.is_file() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(.1)
                token = json.loads(marker.read_text())["url"].partition("#")[2]
                authorization = {"Authorization": "Bearer " + token}
                requests.post(base + "/desktop/api/setup", headers=authorization, timeout=20,
                              json={"institution": "Storefront fixture"}).raise_for_status()
                verify(base, json.loads((home / "operator.json").read_text())["operator"], clip)
            finally:
                try:
                    if authorization and process.poll() is None:
                        requests.post(base + "/desktop/api/quit", headers=authorization, timeout=10).raise_for_status()
                        process.wait(timeout=20)
                finally:
                    if process.poll() is None:
                        process.terminate()
    assert process.returncode == 0
    report.write_text(json.dumps(dict(
        execution="installed", source_commit="76dd1576ccb2a4eb427b766720e5c6d120c7ef13",
        installer_sha256=digest(package), launcher_sha256=digest(launcher),
        shipped_wordpress_plugin=True, disposable_real_woocommerce=True,
        operator_product_draft_and_picker=True, protected_storefront_playback_width=320,
        old_storefront_embed_and_media_revoked=True,
    ), indent=2) + "\n")


if __name__ == "__main__":
    main(*(Path(arg).resolve() for arg in sys.argv[1:]))
