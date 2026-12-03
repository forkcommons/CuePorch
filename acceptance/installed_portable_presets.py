"""Move portable presets between two running CuePorch installations."""

import base64
import hashlib
from io import BytesIO
import json

from PIL import Image
from playwright.sync_api import expect
import requests


def transfer_workspace_presets(sender, receiver, secret):
    sender.reload()
    family_labels = ("Watch appearance and page theme · Festival", "Embed appearance · Festival",
                     "Registration · Festival", "Review defaults", "My upload defaults")
    for label in family_labels:
        sender.get_by_label("Saved preset").select_option(label=label)
        with sender.expect_download() as downloaded:
            sender.get_by_role("button", name="Download preset").click()
        path = downloaded.value.path()
        content = path.read_bytes()
        assert secret.encode() not in content and b"password_hash" not in content and b'"actor"' not in content
        if label.startswith("Registration"):
            invalid = json.loads(content)
            invalid["assets"]["background_image"]["data"] = base64.b64encode(b"bad bytes").decode()
            receiver.get_by_label("Preset file").set_input_files(
                {"name": "damaged.json", "mimeType": "application/json", "buffer": json.dumps(invalid).encode()})
            receiver.get_by_role("button", name="Import preset").click()
            expect(receiver.get_by_role("status")).to_contain_text("asset does not match its checksum")
        receiver.get_by_label("Preset file").set_input_files(path)
        expect(receiver.locator("#presetFileSelection")).to_have_text(label)
        if label in ("Review defaults", "My upload defaults"):
            receiver.get_by_label("New password").fill("destination station password")
        receiver.get_by_role("button", name="Import preset").click()
        if label in ("Review defaults", "My upload defaults"):
            expect(receiver.get_by_role("status")).to_contain_text("Approve replacing")
            receiver.get_by_label("Replace existing settings with this preset").check()
            receiver.get_by_role("button", name="Import preset").click()
        expect(receiver.get_by_role("status")).to_have_text(label + " imported.")

    return len(family_labels)


def check_portable_presets(browser, source, source_key, destination, destination_key):
    operator_headers = {"X-CuePorch-Team": "1"}
    source_headers = operator_headers | {"Authorization": "Bearer " + source_key}
    destination_headers = operator_headers | {"Authorization": "Bearer " + destination_key}
    endpoint = "/api/team/presets/import"
    name = "Festival"
    secret = "original station password"

    def api(method, origin, path, headers, **arguments):
        response = requests.request(method, origin + path, headers=headers, timeout=10, **arguments)
        response.raise_for_status()
        return response.json()

    stream = BytesIO()
    Image.new("RGB", (20, 20), "#164e5a").save(stream, "PNG")
    image = stream.getvalue()
    artwork = api("POST", source, "/api/review-logos", source_headers,
                  files={"logo": ("festival.png", image, "image/png")})["logo"]
    assert artwork == hashlib.sha256(image).hexdigest()
    for surface in ("watch", "embed"):
        api("POST", source, endpoint, source_headers, json={
            "kind": "video_appearance_preset",
            "record": {"surface": surface, "name": name, "settings": {"theme": "dark", "logo": artwork}},
        })
    api("POST", source, endpoint, source_headers, json={
        "kind": "viewer_form_preset", "record": {
            "name": name, "settings": {"enabled": True, "appearance": {"logo": artwork, "background_image": artwork}},
        },
    })
    api("PUT", source, "/api/review-defaults", source_headers,
        json={"auto_create": True, "allow_versions": True, "logo": artwork, "password": secret})
    api("PUT", source, "/api/library/upload-defaults", source_headers,
        json={"visibility": "password", "embed": "disabled", "download": False, "password": secret})
    api("PUT", destination, "/api/review-defaults", destination_headers, json={"auto_create": False, "dark": True})
    api("PUT", destination, "/api/library/upload-defaults", destination_headers,
        json={"upload_metadata": {"allow_public_comments": False}})

    with browser.new_context() as source_context, browser.new_context() as destination_context:
        for context, key in ((source_context, source_key), (destination_context, destination_key)):
            context.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(key)})")
        sender, receiver = source_context.new_page(), destination_context.new_page()
        sender.goto(source + "/operator/presets")
        receiver.goto(destination + "/operator/presets")
        transferred = transfer_workspace_presets(sender, receiver, secret)

    entries = api("GET", destination, "/api/team/presets", destination_headers)["entries"]
    assert len(entries) == transferred
    for entry in entries:
        stored = api("GET", destination, "/api/team/presets/export", destination_headers, params=entry)
        for asset in stored["assets"].values():
            assert hashlib.sha256(base64.b64decode(asset["data"])).hexdigest() == artwork == asset["sha256"]
        assert secret not in json.dumps(stored) and "password_hash" not in json.dumps(stored)
        if entry["kind"] in ("review_defaults", "library_upload_defaults"):
            assert stored["record"]["requires_new_password"]
    review = api("GET", destination, "/api/review-defaults", destination_headers)
    assert review["auto_create"] and not review["dark"] and review["password"]
    assert requests.get(destination + "/api/team/presets", timeout=10).status_code == 403
    return {"preset_families": transferred, "two_running_installations": True, "artwork_sha256": artwork,
            "damaged_artwork_refused": True, "replacement_conflict_checked": True,
            "destination_password_required": True, "no_exported_credentials": True,
            "anonymous_access_refused": True}
