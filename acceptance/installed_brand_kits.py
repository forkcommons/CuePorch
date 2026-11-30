"""Apply a shared logo, colors and retained bookends through product entry points."""

import hashlib
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import uuid

from PIL import Image
from playwright.sync_api import expect
import requests
from installed_recording import DISPLAY_FIXTURE, PROMPTER_SCRIPT, check_guest_prompter, check_voice_prompter


# Original single-glyph test fonts dedicated to the public domain under CC0-1.0.
FIXTURE_FONT = Path(__file__).with_name("fixtures") / "brand-font-block.ttf"
PROBE = "\ue001"


def check_brand_kits(page, browser, base, auth, directory, fixture):
    private = {"visibility": "private", "embed": "disabled", "domains": [], "download": False}
    public = private | {"visibility": "public", "embed": "anywhere"}

    def upload(path, title, privacy):
        with path.open("rb") as source:
            response = requests.post(base + "/api/library/uploads", headers=auth, timeout=30,
                                     data={"privacy": json.dumps(privacy), "upload_id": uuid.uuid4().hex},
                                     files={"file": (title + ".mp4", source, "video/mp4")})
        response.raise_for_status()
        return response.json()["id"]

    def color_clip(color):
        path = fixture.with_name(color + "-brand.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={color}:s=320x180:r=24:d=1",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True)
        return path

    intro = upload(fixture, "Opening for public screenings", private)
    main = upload(color_clip("red"), "Community screening main", public)
    outro = upload(color_clip("blue"), "Closing for public screenings", private)
    url = base + "/api/library/brand-kits"
    work = base + "/api/library/work/" + main
    assert requests.get(url, timeout=10).status_code == 403
    stamp = BytesIO()
    Image.new("RGB", (32, 32), (104, 36, 147)).save(stamp, "PNG")
    logo_bytes = stamp.getvalue()
    logo_hash = hashlib.sha256(logo_bytes).hexdigest()

    def get(path):
        reply = requests.get(path, headers=auth, timeout=10)
        reply.raise_for_status()
        return reply.json()

    page.goto(base + "/operator/brand-kits")
    page.get_by_role("button", name="New brand kit").click()
    page.get_by_label("Kit name").fill("Community screens")
    page.get_by_label("Primary color").fill("#507f11")
    page.get_by_label("Background", exact=True).fill("#221143")
    page.get_by_label("Title font").select_option("mono")
    page.get_by_label("Intro video").select_option(intro)
    page.get_by_label("Outro video").select_option(outro)
    page.get_by_label("Logo image").set_input_files({"name": "screens.png", "mimeType": "image/png", "buffer": logo_bytes})
    page.get_by_label("Custom font").set_input_files(FIXTURE_FONT)
    page.get_by_role("button", name="Save brand kit").click()
    expect(page.locator("#brandKitStatus")).to_have_text("Brand kit saved.")
    [kit] = get(url)["kits"]
    assert kit["intro"]["work"] == intro and kit["outro"]["work"] == outro
    assert kit["style"]["logo"] == logo_hash
    assert kit["style"]["custom_font"] == hashlib.sha256(FIXTURE_FONT.read_bytes()).hexdigest()
    assert requests.get(base + "/watch/work/" + intro, timeout=10).status_code == 404

    page.goto(f"{base}/operator/videos/{main}/appearance")
    page.get_by_label("Progress", exact=True).uncheck()
    page.get_by_label("Reusable brand kit").select_option(kit["id"])
    page.get_by_role("button", name="Use brand kit").click()
    expect(page.get_by_label("Progress", exact=True)).not_to_be_checked()
    expect(page.get_by_label("Title font")).to_have_value("mono")
    expect(page.get_by_alt_text("Publisher logo")).to_be_visible()
    page.get_by_role("button", name="Save appearance").click()
    expect(page.locator("#appearanceMessage")).to_have_text("Appearance saved.")
    view_settings = get(work + "/appearance/watch")["settings"]
    assert view_settings["background"] == "#221143" and view_settings["logo"] == logo_hash
    assert not view_settings["progress"]
    assert view_settings["custom_font"] == kit["style"]["custom_font"]
    preset_name = "Community preset"
    for surface in ("watch", "embed"):
        if surface == "embed":
            with page.expect_response(work + "/appearance/embed"):
                page.get_by_label("Player surface").select_option(surface)
        page.get_by_label("Reusable brand kit").select_option(kit["id"])
        page.get_by_role("button", name="Use brand kit").click()
        page.get_by_label("Show video title").check()
        page.get_by_label("Save as a named preset").fill(preset_name)
        page.get_by_role("button", name="Save appearance").click()
        expect(page.locator("#appearanceMessage")).to_have_text("Appearance saved.")
        expect(page.locator("#selectedPreset").locator("option", has_text=preset_name)).to_have_count(1)

    page.goto(f"{base}/operator/videos/{main}/timeline")
    page.get_by_label("Reusable brand kit").select_option(kit["id"])
    page.get_by_role("button", name="Use brand kit").click()
    expect(page.locator("#timelineStatus")).to_have_text("Draft saved.")
    page.get_by_role("button", name="Use brand kit").click()
    expect(page.locator("#timelineStatus")).to_have_text("Draft saved.")
    page.reload()
    expect(page.locator("#timelineBrandSources")).to_contain_text("Intro: Opening for public screenings")
    expect(page.locator("#timelineBrandSources")).to_contain_text("Outro: Closing for public screenings")
    expect(page.locator("#timelineDuration")).to_have_text("3 seconds")
    assert get(work + "/timeline")["settings"]["brand"]["revision"] == kit["revision"]
    page.locator("#timelineClips").get_by_role("button", name="Community screening main").click()
    page.locator("#timelineLayerText").fill(PROBE)
    page.locator("#timelineLayerFont").select_option("brand")
    page.locator("#applyTimelineText").click()
    expect(page.locator("#timelineStatus")).to_have_text("Draft saved.")
    expect(page.locator("#timelineTextPreview")).to_be_visible()
    preview = page.locator("#timelineTextPreview").evaluate("async image => Array.from(new Uint8Array(await (await fetch(image.src)).arrayBuffer()))")
    with Image.open(BytesIO(bytes(preview))) as image:
        alpha = image.getchannel("A")
        bounds = alpha.getbbox()
        assert bounds is not None
        left, top, right, bottom = bounds
        assert right - left >= 14 and bottom - top >= 14
        assert alpha.getpixel(((left + right) // 2, (top + bottom) // 2)) == 255
    saved = requests.put(url + "/" + kit["id"], headers=auth, timeout=10, json={
        "name": "Community screens revised", "intro": intro, "outro": outro, "revision": kit["revision"],
        "style": kit["style"] | {"background": "#113322", "custom_font": None},
    })
    saved.raise_for_status()
    assert requests.delete(url + "/" + kit["id"], headers=auth, timeout=10,
                           json={"revision": kit["revision"]}).status_code == 409
    assert requests.delete(url + "/" + kit["id"], headers=auth, timeout=10,
                           json={"revision": saved.json()["revision"]}).status_code == 204
    assert not get(url)["kits"]
    page.reload()
    expect(page.locator("#timelineBrandSources")).to_contain_text("Community screens")
    expect(page.get_by_label("Background color")).to_have_value("#221143")
    assert get(work + "/appearance/watch")["settings"] == view_settings
    page.locator("#timelineClips").get_by_role("button", name="Community screening main").click()
    expect(page.locator("#timelineTextPreview")).to_be_visible()

    appearance = browser.new_page()
    appearance.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(auth['Authorization'][7:])})")
    appearance.goto(f"{base}/operator/videos/{main}/appearance")
    for surface in ("watch", "embed"):
        if surface == "embed":
            with appearance.expect_response(work + "/appearance/embed"):
                appearance.get_by_label("Player surface").select_option(surface)
        appearance.get_by_role("button", name="Use CuePorch defaults").click()
        expect(appearance.locator("#appearanceMessage")).to_have_text("Default appearance restored.")
        appearance.get_by_label("Saved preset").select_option(preset_name)
        expect(appearance.get_by_role("button", name="Remove custom title font")).to_be_visible()
        expect(appearance.get_by_label("Background", exact=True)).to_have_value("#221143")
        appearance.get_by_role("button", name="Save appearance").click()
        expect(appearance.locator("#appearanceMessage")).to_have_text("Appearance saved.")
        reapplied = get(work + "/appearance/" + surface)["settings"]
        assert reapplied["custom_font"] == kit["style"]["custom_font"] and reapplied["logo"] == logo_hash
    appearance.close()

    page.get_by_role("button", name="Render as a new version").click()
    expect(page.locator("#timelineStatus")).to_have_text("New version saved.", timeout=90000)
    with browser.new_context() as guest:
        viewer = guest.new_page()
        for surface, title_selector in (("embed", ".player-brand span"), ("watch", "h1")):
            if surface == "embed":
                viewer.goto(base + "/watch")
                embed_url = f"{base}/embed/work/{main}"
                with viewer.expect_response(embed_url) as loaded:
                    viewer.evaluate("""url => {
                      const frame = document.createElement('iframe');
                      frame.src = url;
                      frame.width = '800';
                      frame.height = '600';
                      document.body.append(frame);
                    }""", embed_url)
                assert loaded.value.status == 200, (loaded.value.status, loaded.value.request.header_value("sec-fetch-dest"))
                player = viewer.frame_locator("iframe")
            else:
                viewer.goto(f"{base}/watch/work/{main}")
                player = viewer
            expect(player.locator("body")).to_have_attribute("data-font", "mono")
            expect(player.locator("body")).to_have_css("background-color", "rgb(34, 17, 67)")
            logo = player.get_by_alt_text("Publisher logo")
            expect(logo).to_be_visible()
            assert logo.evaluate("async image => { await image.decode(); return image.naturalWidth; }") == 32
            title = player.locator(title_selector)
            expect(title).to_be_visible()
            glyph = title.evaluate("""async (node, probe) => {
              const family = getComputedStyle(node).fontFamily;
              if (!family.startsWith('CuePorchTitle,') || !(await document.fonts.load('48px ' + family, probe)).length) return 0;
              const canvas = document.createElement('canvas');
              const ctx = canvas.getContext('2d');
              ctx.font = '48px ' + family;
              ctx.fillText(probe, 10, 60);
              return ctx.getImageData(0, 0, canvas.width, canvas.height).data.filter((value, index) =>
                index % 4 === 3 && value === 255).length;
            }""", PROBE)
            assert glyph >= 400, (surface, glyph)
        samples = viewer.locator("video").evaluate("""async video => {
          video.muted = true; await video.play(); video.pause();
          const canvas = document.createElement("canvas");
          canvas.width = canvas.height = 1;
          const paint = canvas.getContext("2d");
          const result = [];
          for (const time of [.25, 1.25, 2.25]) {
            const frame = new Promise(resolve => video.addEventListener("seeked", resolve, {once: true}));
            video.currentTime = time;
            await frame;
            paint.drawImage(video, video.videoWidth * .7, video.videoHeight / 2, 1, 1, 0, 0, 1, 1);
            result.push(Array.from(paint.getImageData(0, 0, 1, 1).data).slice(0, 3));
          }
          const frame = new Promise(resolve => video.addEventListener("seeked", resolve, {once: true}));
          video.currentTime = 1.25;
          await frame;
          paint.drawImage(video, video.videoWidth * .495, video.videoHeight * .47, 1, 1, 0, 0, 1, 1);
          return {duration: video.duration, result, glyph: Array.from(paint.getImageData(0, 0, 1, 1).data).slice(0, 3)};
        }""")
    assert 2.95 <= samples["duration"] <= 3.05, samples
    for expected, rgb in zip((1, 0, 2), samples["result"], strict=True):
        assert all(value >= 190 if channel == expected else value < 75 for channel, value in enumerate(rgb)), rgb

    assert min(samples["glyph"]) > 220, samples

    export = fixture.with_name("brand-kit-export")
    exporter = Path(__file__).resolve().parents[1] / "export_institution.py"
    subprocess.run([sys.executable, str(exporter), str(directory / "collection"),
                    str(directory / "institution.sqlite"), str(export)], check=True)
    rights = json.loads((export / "rights-and-routes.json").read_text(encoding="utf8"))
    portable = next(row["settings"] for row in rights["team_brand_kit_revision"] if row["revision"] == kit["revision"])
    assert portable["intro"] == kit["intro"] and portable["outro"] == kit["outro"]
    assert (export / portable["style"]["artwork"]["path"]).read_bytes() == logo_bytes
    assert (export / portable["style"]["font_asset"]["path"]).read_bytes() == FIXTURE_FONT.read_bytes()
    return dict(custom_timeline_glyph_verified=True, portable_brand_font_verified=True,
                watch_and_embed_presets_retained_custom_glyph_palette_and_logo=True,
                reused_player_palette_font_and_logo=True, original_private_asset_stayed_private=True,
                render_pixels_intro_program_outro=samples["result"], versioned_kit_survived_update_and_removal=True,
                portable_brand_kit_artwork_verified=True)


def check_studio_brand_kits(page, base, auth, playwright=None, speech=None):
    endpoint = base + "/api/library/brand-kits"
    badge = (235, 25, 106)
    logo_stream = BytesIO()
    Image.new("RGB", (40, 40), badge).save(logo_stream, "PNG")
    artwork = logo_stream.getvalue()
    uploaded = requests.post(base + "/api/review-logos", headers=auth, timeout=10,
                             files={"logo": ("studio-kit.png", artwork, "image/png")})
    uploaded.raise_for_status()
    settings = dict(name="Studio rehearsal", style={"logo": uploaded.json()["logo"], "font": "mono",
                    "primary": "#a40047", "text": "#eeeebb", "background": "#21114f"})
    created = requests.post(endpoint, headers=auth, timeout=10, json=settings)
    created.raise_for_status()
    kit = created.json()
    page.add_init_script("(" + DISPLAY_FIXTURE + ")()")

    def expect_logo_on_canvas(studio):
        studio.wait_for_function("""expected => {
          const c = document.querySelector('#recordCanvas');
          const actual = c.getContext('2d').getImageData(c.width * .91, c.height * .89, 1, 1).data;
          return expected.every((value, index) => Math.abs(actual[index] - value) < 10);
        }""", arg=badge)

    def record_pixel(studio, prompt_running=False, palette=None):
        studio.get_by_role("button", name="Start recording", exact=True).click()
        expect(studio.locator("#recordStatus")).to_have_text("Recording.")
        if prompt_running:
            expect(studio.get_by_role("region", name="Teleprompter script")).to_be_visible()
            studio.wait_for_function("() => document.querySelector('#recordPrompter').scrollTop > 12")
        expect(studio.locator("#recordTime")).to_have_text("0:02", timeout=6500)
        studio.get_by_role("button", name="Stop", exact=True).click()
        expect(studio.locator("#recordStatus")).to_contain_text("Recording ready.")
        result = studio.get_by_label("Finished recording").evaluate("""async (video, expected) => {
          const canvas = document.createElement('canvas');
          canvas.width = canvas.height = 1;
          const paint = canvas.getContext('2d');
          const decoded = await new Promise((resolve, reject) => {
            let request, rgb = null;
            const finish = () => {
              video.cancelVideoFrameCallback(request);
              clearTimeout(timeout);
              paint.drawImage(video, video.videoWidth * .5, video.videoHeight * .44, 1, 1, 0, 0, 1, 1);
              const glyph = Array.from(paint.getImageData(0, 0, 1, 1).data).slice(0, 3);
              paint.drawImage(video, video.videoWidth * .2, video.videoHeight * .1, 1, 1, 0, 0, 1, 1);
              const palette = Array.from(paint.getImageData(0, 0, 1, 1).data).slice(0, 3);
              resolve({rgb, glyph, palette, width: video.videoWidth, time: video.currentTime});
            };
            const sample = () => {
              paint.drawImage(video, Math.floor(video.videoWidth * .91), Math.floor(video.videoHeight * .89), 1, 1, 0, 0, 1, 1);
              rgb = Array.from(paint.getImageData(0,0,1,1).data).slice(0, 3);
              if (expected.every((value, index) => Math.abs(rgb[index] - value) < 24)) finish();
              else request = video.requestVideoFrameCallback(sample);
            };
            const timeout = setTimeout(finish, 4500);
            request = video.requestVideoFrameCallback(sample);
            video.muted = true;
            video.play().catch(reject);
          });
          video.pause();
          return decoded;
        }""", badge)
        assert result["rgb"] and result["width"] == (720 if palette else 1280), result
        assert all(abs(actual - expected) < 24 for actual, expected in zip(result["rgb"], badge, strict=True)), result
        if palette:
            assert all(abs(actual - expected) < 16 for actual, expected in zip(result["palette"], palette, strict=True)), result
        if prompt_running:
            assert result["glyph"][0] > 220 and result["glyph"][1] > 220, result
        return result["rgb"]

    standalone = page.context.browser.new_page()
    standalone.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(auth['Authorization'][7:])})")
    standalone.add_init_script("(" + DISPLAY_FIXTURE + ")()")
    standalone.goto(base + "/operator/record")
    picker = standalone.get_by_label("Recording brand kit")
    picker.select_option(kit["id"])
    standalone.get_by_label("Aspect ratio").select_option("1:1")
    expect(standalone.get_by_label("Canvas color")).to_have_value("#21114f")
    expect_logo_on_canvas(standalone)
    standalone.get_by_role("button", name="Share screen", exact=True).click()
    expect(standalone.locator("#recordStatus")).to_have_text("Screen sharing is ready.")

    now = datetime.now(timezone.utc)
    schedule = {name: (now + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M")
                for name, offset in (("start", -1), ("end", 18))}
    response = requests.post(base + "/api/live-events", headers=auth, timeout=10, json={
        "title": "Scene kit rehearsal", "visibility": "private", "type": "live", "latency": "standard",
        "schedule": schedule | {"timezone": "UTC", "repeat": "none"}, "save_replay": False,
    })
    response.raise_for_status()
    event = response.json()
    suffix = f"{event['id']}/{event['occurrences'][0]['id']}"
    studio_path = f"/operator/live-events/{suffix}/studio"
    scenes_api = base + f"/api/live-events/{suffix}/scenes"
    page.goto(base + studio_path)
    page.get_by_label("Production mode").select_option("record")
    page.get_by_text("Scenes and graphics", exact=True).click()
    scenes = page.locator("#studioScenes")
    scenes.get_by_label("Reusable brand kit").select_option(kit["id"])
    scenes.get_by_role("button", name="Use brand kit").click()
    status = scenes.locator("#studioSceneStatus")
    expect(status).to_have_text("Scenes saved.")
    brand = requests.get(scenes_api, headers=auth, timeout=10).json()["brand"]
    assert brand == {"primary": "#a40047", "text": "#eeeebb", "logo": "kit-" + kit["revision"], "font": "mono"}
    image = scenes_api + "/image/" + brand["logo"]
    assert requests.get(image, timeout=10).status_code == 403
    assert requests.get(image, headers=auth, timeout=10).content == artwork
    scenes.get_by_label("Scene template").select_option(label="Opening title")
    scenes.get_by_role("button", name="Add scene", exact=True).click()
    expect(scenes.get_by_role("button", name="Opening title", exact=True)).to_be_visible()
    scenes.get_by_role("button", name="Take scene").click()
    expect(status).to_have_text("On stage: Opening title")
    expect_logo_on_canvas(page)

    update = requests.put(endpoint + "/" + kit["id"], headers=auth, timeout=10,
                          data={"settings": json.dumps(settings | {"revision": kit["revision"],
                               "style": settings["style"] | {"background": "#113322"}})},
                          files={"font": (FIXTURE_FONT.name, FIXTURE_FONT.read_bytes(), "font/ttf")})
    update.raise_for_status()
    kit = update.json()
    page.reload()
    if not scenes.evaluate("panel => panel.open"):
        page.get_by_text("Scenes and graphics", exact=True).click()
    scenes.get_by_label("Reusable brand kit").select_option(kit["id"])
    scenes.get_by_role("button", name="Use brand kit").click()
    expect(status).to_have_text("Scenes saved.")
    scenes.get_by_role("button", name="Opening title", exact=True).click()
    scene_form = scenes.locator("#studioSceneForm")
    scene_form.get_by_label("Scene name", exact=True).fill(PROBE)
    scene_form.get_by_role("button", name="Save scene", exact=True).click()
    expect(status).to_have_text("Scenes saved.")
    brand = requests.get(scenes_api, headers=auth, timeout=10).json()["brand"]
    assert brand["font"] == "custom-" + kit["style"]["custom_font"]
    font = base + "/api/library/brand-kits/font/" + kit["style"]["custom_font"]
    assert requests.get(font, timeout=10).status_code == 403
    assert requests.get(font, headers=auth, timeout=10).content == FIXTURE_FONT.read_bytes()

    removal = requests.delete(endpoint + "/" + kit["id"], headers=auth, timeout=10, json={"revision": kit["revision"]})
    assert removal.status_code == 204
    standalone.bring_to_front()
    recording = record_pixel(standalone, palette=(33, 17, 79))
    standalone.close()
    page.reload()
    if not scenes.evaluate("panel => panel.open"):
        page.get_by_text("Scenes and graphics", exact=True).click()
    scenes.get_by_role("button", name=PROBE, exact=True).click()
    expect(scenes.get_by_label("Graphic font")).to_have_value(brand["font"])
    expect(scenes.get_by_label("Event logo")).to_have_value(brand["logo"])
    scenes.get_by_role("button", name="Take scene").click()
    expect_logo_on_canvas(page)
    page.wait_for_function("""() => {
      const canvas = document.querySelector('#recordCanvas');
      const ctx = canvas.getContext('2d');
      return [[.49, .44], [.50, .44], [.51, .44]].every(([x, y]) =>
        ctx.getImageData(canvas.width * x, canvas.height * y, 1, 1).data[0] > 220);
    }""")
    page.get_by_label("Production mode").select_option("record")
    page.get_by_text("Teleprompter", exact=True).click()
    page.get_by_label("Script", exact=True).fill(PROMPTER_SCRIPT)
    page.get_by_text("Teleprompter", exact=True).click()
    event_recording = record_pixel(page, prompt_running=True)
    result = dict(live_scene_custom_glyph_verified=True, record_studio_logo_rgb=recording, live_scene_recording_logo_rgb=event_recording,
                  live_scene_font_and_colors_persisted=True, retained_event_logo_after_kit_removal=True,
                  standalone_recording_retained_logo_and_palette_after_kit_removal=True,
                  event_artwork_requires_staff=True, teleprompter_reopens_and_scrolls_for_live_studio_recording=True)
    if speech:
        result["voice_prompter"] = check_voice_prompter(playwright, base, auth, speech, studio_path)
        result["guest_voice_prompter"] = check_guest_prompter(
            playwright, base, auth, speech, base + f"/api/live-events/{suffix}/speakers",
        )
    return result
